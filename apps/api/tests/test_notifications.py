"""Channel preferences, quiet hours, the delivery gate and on-call escalation.

Everything runs on SQLite with fake channel senders: no email, SMS, voice or push provider is
contacted.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core.enums import (
    ActionType,
    AlertSeverity,
    DeliveryStatus,
    EventStatus,
    HeldStatus,
    NotificationChannel,
    PageStatus,
)

from app.models import (
    ActionDelivery,
    Event,
    HeldNotification,
    NotificationPrefs,
    OnCallPage,
    OnCallSchedule,
    OnCallShift,
    Trigger,
    TriggerAction,
    User,
)
from app.services import oncall
from app.services.flags import ensure_defaults
from app.services.notifications import (
    DEFAULT_CHANNELS,
    AlertMessage,
    DeliveryGate,
    Dispatcher,
    PrefsView,
    decide,
    quiet_window_end,
    safe_path,
    severity_for_preset,
)
from app.services.orchestrator import ActionOrchestrator

CH = NotificationChannel
SEV = AlertSeverity


async def set_flags(client: AsyncClient, session_factory, keys: list[str], on: bool = True) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = :v WHERE key = :k"),
                {"v": 1 if on else 0, "k": key},
            )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@dataclass
class FakeChannel:
    channel: NotificationChannel
    log: list = field(default_factory=list)
    ok: bool = True

    async def send(self, recipient, message) -> bool:  # noqa: ANN001
        self.log.append((recipient.user_id, message.title))
        return self.ok


@pytest.fixture
def senders() -> dict[NotificationChannel, FakeChannel]:
    return {c: FakeChannel(c) for c in NotificationChannel}


@pytest.fixture
def dispatcher(client: AsyncClient, senders) -> Dispatcher:  # noqa: ANN001
    d = Dispatcher(senders, client._app.state.flags)  # type: ignore[attr-defined]
    client._app.state.dispatcher = d  # type: ignore[attr-defined]
    return d


def at(hour: int, minute: int = 0, day: int = 10) -> datetime:
    return datetime(2026, 10, day, hour, minute, tzinfo=UTC)


# ---------------------------------------------------------------- pure decisions


class TestDecide:
    quiet = PrefsView(quiet_enabled=True, quiet_start="22:00", quiet_end="07:00")

    def test_window_wraps_midnight_and_reports_end(self) -> None:
        assert quiet_window_end(self.quiet, at(23, 30)) == at(7, 0, day=11)
        assert quiet_window_end(self.quiet, at(3, 0)) == at(7, 0)
        assert quiet_window_end(self.quiet, at(12, 0)) is None
        assert quiet_window_end(self.quiet, at(7, 0)) is None  # end is exclusive
        assert quiet_window_end(self.quiet, at(22, 0)) == at(7, 0, day=11)

    def test_same_day_window_and_time_zone(self) -> None:
        lunch = PrefsView(quiet_enabled=True, quiet_start="12:00", quiet_end="13:00")
        assert quiet_window_end(lunch, at(12, 30)) == at(13, 0)
        assert quiet_window_end(lunch, at(13, 0)) is None
        lagos = PrefsView(
            quiet_enabled=True, quiet_start="22:00", quiet_end="07:00", quiet_tz="Africa/Lagos"
        )
        # 21:30 UTC is 22:30 in Lagos (UTC+1): inside, ending 07:00 local = 06:00 UTC.
        assert quiet_window_end(lagos, at(21, 30)) == at(6, 0, day=11)
        assert quiet_window_end(lagos, at(10, 0)) is None

    def test_disabled_or_degenerate_window_is_never_quiet(self) -> None:
        assert quiet_window_end(PrefsView(), at(23)) is None
        same = PrefsView(quiet_enabled=True, quiet_start="08:00", quiet_end="08:00")
        assert quiet_window_end(same, at(8)) is None
        bad = PrefsView(quiet_enabled=True, quiet_start="25:00", quiet_end="07:00")
        assert quiet_window_end(bad, at(23)) is None

    def test_non_critical_is_held_critical_bypasses(self) -> None:
        held = decide(self.quiet, SEV.WARNING, CH.EMAIL, at(23))
        assert held.outcome == "HOLD" and held.release_at == at(7, 0, day=11)
        assert decide(self.quiet, SEV.INFO, CH.PUSH, at(23)).outcome == "HOLD"
        assert decide(self.quiet, SEV.CRITICAL, CH.SMS, at(23)).outcome == "SEND"

    def test_critical_held_when_bypass_is_off(self) -> None:
        strict = PrefsView(
            quiet_enabled=True, quiet_start="22:00", quiet_end="07:00", critical_bypass=False
        )
        assert decide(strict, SEV.CRITICAL, CH.SMS, at(23)).outcome == "HOLD"

    def test_push_mode_downgrades_other_channels(self) -> None:
        mode = PrefsView(
            quiet_enabled=True, quiet_start="22:00", quiet_end="07:00", quiet_mode="PUSH"
        )
        assert decide(mode, SEV.WARNING, CH.PUSH, at(23)).outcome == "SEND"
        down = decide(mode, SEV.WARNING, CH.EMAIL, at(23))
        assert down.outcome == "DOWNGRADE" and down.channel is CH.PUSH
        assert decide(mode, SEV.CRITICAL, CH.SMS, at(23)).outcome == "SEND"

    def test_channel_choice_is_honoured_per_severity(self) -> None:
        prefs = PrefsView(channels={"WARNING": ["EMAIL"], "CRITICAL": ["VOICE", "BOGUS"]})
        assert decide(prefs, SEV.WARNING, CH.EMAIL, at(12)).outcome == "SEND"
        assert decide(prefs, SEV.WARNING, CH.PUSH, at(12)).outcome == "SKIP"
        assert decide(prefs, SEV.CRITICAL, CH.VOICE, at(12)).outcome == "SEND"
        assert decide(prefs, SEV.CRITICAL, CH.SMS, at(12)).outcome == "SKIP"
        # A severity the user never configured falls back to the defaults.
        assert decide(prefs, SEV.INFO, CH.PUSH, at(12)).outcome == "SEND"
        assert decide(prefs, SEV.INFO, CH.SMS, at(12)).outcome == "SKIP"

    def test_flags_off_ignore_the_rules(self) -> None:
        prefs = PrefsView(
            channels={"WARNING": ["EMAIL"]},
            quiet_enabled=True,
            quiet_start="22:00",
            quiet_end="07:00",
        )
        assert (
            decide(prefs, SEV.WARNING, CH.PUSH, at(23), use_prefs=False, use_quiet=False).outcome
            == "SEND"
        )

    def test_severity_mapping_and_paths(self) -> None:
        assert severity_for_preset("fall_detected") is SEV.CRITICAL
        assert severity_for_preset("loitering") is SEV.CRITICAL
        assert severity_for_preset("no-such-preset") is SEV.WARNING
        assert safe_path("/cameras/src_1") == "/cameras/src_1"
        assert safe_path("https://evil.example/x") is None
        assert safe_path("//evil.example/x") is None
        assert safe_path("javascript:alert(1)") is None


# ---------------------------------------------------------------- dispatcher


async def _user(session_factory, email: str) -> User:  # noqa: ANN001
    async with session_factory() as session:
        return (await session.execute(sa.select(User).where(User.email == email))).scalar_one()


async def _new_user(session_factory, org_id: str, email: str) -> User:  # noqa: ANN001
    """Users whose address passes the email action's validation (it refuses ``.test``)."""
    from visionpilot_core.enums import UserRole

    from app.security import hash_password

    async with session_factory() as session:
        user = User(
            org_id=org_id, email=email, password_hash=hash_password("x"), role=UserRole.MEMBER
        )
        session.add(user)
        await session.commit()
        return user


async def _save_prefs(session_factory, user: User, **values) -> None:  # noqa: ANN001
    base = {
        "quiet_enabled": False,
        "quiet_start": "22:00",
        "quiet_end": "07:00",
        "quiet_tz": "UTC",
        "critical_bypass": True,
        "quiet_mode": "HOLD",
        "channels": {},
    }
    base.update(values)
    async with session_factory() as session:
        session.add(NotificationPrefs(user_id=user.id, org_id=user.org_id, **base))
        await session.commit()


class TestDispatcher:
    async def test_defaults_without_flags(
        self, client, seeded, session_factory, dispatcher, senders
    ) -> None:  # noqa: ANN001
        user = await _user(session_factory, seeded["member_email"])
        await _save_prefs(session_factory, user, channels={"WARNING": ["SMS"]})
        async with session_factory() as session:
            results = await dispatcher.notify_user(
                session, user, AlertMessage(SEV.WARNING, "t", "b", "/x"), at(12)
            )
        # Both flags off: the saved choice is ignored and the defaults apply.
        assert {r.channel for r in results} == set(DEFAULT_CHANNELS[SEV.WARNING])
        assert senders[CH.SMS].log == []

    async def test_choices_and_quiet_hours_when_flags_on(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.channel_prefs", "feature.quiet_hours"])
        user = await _user(session_factory, seeded["member_email"])
        await _save_prefs(
            session_factory,
            user,
            channels={"WARNING": ["SMS", "EMAIL"]},
            quiet_enabled=True,
        )
        async with session_factory() as session:
            day = await dispatcher.notify_user(
                session, user, AlertMessage(SEV.WARNING, "day", "b"), at(12)
            )
            await session.commit()
        assert sorted(r.channel.value for r in day) == ["EMAIL", "SMS"]
        assert [e[1] for e in senders[CH.SMS].log] == ["day"]
        assert senders[CH.PUSH].log == []

        async with session_factory() as session:
            night = await dispatcher.notify_user(
                session, user, AlertMessage(SEV.WARNING, "night", "b"), at(23)
            )
            await session.commit()
        assert {r.outcome for r in night} == {"HELD"}
        assert len(senders[CH.SMS].log) == 1  # nothing sent at night
        async with session_factory() as session:
            held = (await session.execute(sa.select(HeldNotification))).scalars().all()
        assert sorted(h.channel.value for h in held) == ["EMAIL", "SMS"]
        assert all(h.release_at.replace(tzinfo=UTC) == at(7, 0, day=11) for h in held)

    async def test_release_sweep_sends_once_after_the_window(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        user = await _user(session_factory, seeded["member_email"])
        await _save_prefs(session_factory, user, quiet_enabled=True)
        async with session_factory() as session:
            await dispatcher.notify_user(
                session, user, AlertMessage(SEV.WARNING, "held", "b"), at(23)
            )
            await session.commit()
        assert senders[CH.PUSH].log == []

        async with session_factory() as session:
            assert await dispatcher.release_held(session, at(5)) == 0  # still quiet
            await session.commit()
        async with session_factory() as session:
            assert await dispatcher.release_held(session, at(7, 1, day=11)) == 2
            await session.commit()
        async with session_factory() as session:
            assert await dispatcher.release_held(session, at(8, 0, day=11)) == 0
        assert [e[1] for e in senders[CH.PUSH].log] == ["held"]
        async with session_factory() as session:
            states = (await session.execute(sa.select(HeldNotification.status))).scalars().all()
        assert set(states) == {HeldStatus.SENT}

    async def test_critical_bypasses_unless_the_user_forbids(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        user = await _user(session_factory, seeded["member_email"])
        await _save_prefs(session_factory, user, quiet_enabled=True, critical_bypass=True)
        async with session_factory() as session:
            res = await dispatcher.notify_user(
                session, user, AlertMessage(SEV.CRITICAL, "fire", "b"), at(23)
            )
        assert {r.outcome for r in res} == {"SENT"}
        assert senders[CH.SMS].log

    async def test_admin_fanout_reaches_owner_not_member(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        async with session_factory() as session:
            count = await dispatcher.notify_admins(
                session, seeded["org_id"], AlertMessage(SEV.INFO, "x", "y"), at(12)
            )
        owner = await _user(session_factory, seeded["owner_email"])
        member = await _user(session_factory, seeded["member_email"])
        ids = {entry[0] for entry in senders[CH.PUSH].log}
        assert owner.id in ids and member.id not in ids
        assert count >= 1


# ---------------------------------------------------------------- delivery gate


async def _delivery(session_factory, seeded, action_type, target, config) -> str:  # noqa: ANN001
    async with session_factory() as session:
        trigger = Trigger(
            org_id=seeded["org_id"],
            source_id=seeded["source_id"],
            name="t",
            preset_id="loitering",
        )
        session.add(trigger)
        await session.flush()
        action = TriggerAction(trigger_id=trigger.id, type=action_type, config=config, position=0)
        session.add(action)
        event = Event(
            org_id=seeded["org_id"],
            source_id=seeded["source_id"],
            trigger_id=trigger.id,
            status=EventStatus.CONFIRMED,
            confidence=0.9,
            summary="Someone is loitering",
            captured_at=datetime.now(UTC),
            dedup_key="k1",
        )
        session.add(event)
        await session.flush()
        delivery = ActionDelivery(
            event_id=event.id,
            trigger_action_id=action.id,
            target=target,
            idempotency_key=f"idem-{event.id}",
        )
        session.add(delivery)
        await session.commit()
        return delivery.id


async def _run_delivery(session_factory, orchestrator, delivery_id) -> ActionDelivery:  # noqa: ANN001
    async with session_factory() as session:
        await orchestrator.execute_delivery(session, delivery_id)
        await session.commit()
    async with session_factory() as session:
        return (
            await session.execute(sa.select(ActionDelivery).where(ActionDelivery.id == delivery_id))
        ).scalar_one()


class TestDeliveryGate:
    def _orch(self, dispatcher) -> ActionOrchestrator:  # noqa: ANN001
        return ActionOrchestrator(gate=DeliveryGate(dispatcher))

    def _window_now(self) -> dict:
        now = datetime.now(UTC)
        return {
            "quiet_enabled": True,
            "quiet_start": (now - timedelta(minutes=30)).strftime("%H:%M"),
            "quiet_end": (now + timedelta(minutes=30)).strftime("%H:%M"),
        }

    async def test_critical_event_bypasses_quiet_hours(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        await _save_prefs(session_factory, user, **self._window_now())
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        row = await _run_delivery(session_factory, self._orch(dispatcher), did)
        assert row.status is DeliveryStatus.SENT  # dry run sends

    async def test_critical_held_when_user_disallows_bypass(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        await _save_prefs(session_factory, user, critical_bypass=False, **self._window_now())
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        row = await _run_delivery(session_factory, self._orch(dispatcher), did)
        assert row.status is DeliveryStatus.PENDING
        assert row.attempts == 0
        assert row.next_attempt_at is not None
        assert row.next_attempt_at.replace(tzinfo=UTC) > datetime.now(UTC)

    async def test_channel_turned_off_suppresses(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.channel_prefs"])
        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        await _save_prefs(session_factory, user, channels={"CRITICAL": ["PUSH"]})
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        row = await _run_delivery(session_factory, self._orch(dispatcher), did)
        assert row.status is DeliveryStatus.SUPPRESSED
        assert "turned off" in (row.error or "")

    async def test_push_mode_sends_a_push_instead(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        await _save_prefs(
            session_factory,
            user,
            critical_bypass=False,
            quiet_mode="PUSH",
            **self._window_now(),
        )
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        row = await _run_delivery(session_factory, self._orch(dispatcher), did)
        assert row.status is DeliveryStatus.SENT
        assert "push" in (row.error or "")
        assert [e[0] for e in senders[CH.PUSH].log] == [user.id]
        assert row.attempts == 0

    async def test_flags_off_and_unknown_targets_pass_through(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        await _save_prefs(session_factory, user, channels={"CRITICAL": []}, quiet_enabled=True)
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        assert (await _run_delivery(session_factory, self._orch(dispatcher), did)).status is (
            DeliveryStatus.SENT
        )
        await set_flags(client, session_factory, ["feature.channel_prefs"])
        stranger = "stranger@example.com"
        did2 = await _delivery_again(session_factory, seeded, stranger)
        assert (await _run_delivery(session_factory, self._orch(dispatcher), did2)).status is (
            DeliveryStatus.SENT
        )

    async def test_other_org_user_is_not_matched(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.channel_prefs"])
        intruder = await _new_user(session_factory, seeded["other_org_id"], "alice@example.com")
        await _save_prefs(session_factory, intruder, channels={"CRITICAL": []})
        did = await _delivery(
            session_factory,
            seeded,
            ActionType.EMAIL,
            intruder.email,
            {"recipients": [intruder.email]},
        )
        # The address belongs to a user of another organisation, whose preferences must not
        # apply to this organisation's alert.
        assert (await _run_delivery(session_factory, self._orch(dispatcher), did)).status is (
            DeliveryStatus.SENT
        )

    async def test_gate_failure_does_not_block_the_alert(
        self,
        client,
        seeded,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        class Broken:
            async def check(self, *a, **k):  # noqa: ANN002, ANN003, ANN202
                raise RuntimeError("db down")

        user = await _new_user(session_factory, seeded["org_id"], "alice@example.com")
        did = await _delivery(
            session_factory, seeded, ActionType.EMAIL, user.email, {"recipients": [user.email]}
        )
        orch = ActionOrchestrator(gate=Broken())  # type: ignore[arg-type]
        assert (await _run_delivery(session_factory, orch, did)).status is DeliveryStatus.SENT


async def _delivery_again(session_factory, seeded, email: str) -> str:  # noqa: ANN001
    async with session_factory() as session:
        trigger = (await session.execute(sa.select(Trigger))).scalars().first()
        action = TriggerAction(
            trigger_id=trigger.id, type=ActionType.EMAIL, config={"recipients": [email]}, position=1
        )
        session.add(action)
        event = (await session.execute(sa.select(Event))).scalars().first()
        await session.flush()
        delivery = ActionDelivery(
            event_id=event.id,
            trigger_action_id=action.id,
            target=email,
            idempotency_key=f"idem2-{action.id}",
        )
        session.add(delivery)
        await session.commit()
        return delivery.id


# ---------------------------------------------------------------- preferences API


class TestPrefsApi:
    async def test_flags_gate_the_routes_and_fields(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["member_email"])
        assert (await client.get("/api/notifications/prefs", headers=headers)).status_code == 404
        await set_flags(client, session_factory, ["feature.channel_prefs"])
        ok = await client.get("/api/notifications/prefs", headers=headers)
        assert ok.status_code == 200
        body = ok.json()
        assert body["channelPrefsEnabled"] is True and body["quietHoursEnabled"] is False
        assert body["channels"]["CRITICAL"] == ["PUSH", "SMS", "EMAIL"]
        # Quiet-hours fields are refused while that flag is off.
        refused = await client.put(
            "/api/notifications/prefs", headers=headers, json={"quietEnabled": True}
        )
        assert refused.status_code == 404

    async def test_save_validate_and_isolate(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.channel_prefs", "feature.quiet_hours"])
        member = await auth(seeded["member_email"])
        owner = await auth(seeded["owner_email"])
        saved = await client.put(
            "/api/notifications/prefs",
            headers=member,
            json={
                "channels": {"WARNING": ["EMAIL", "EMAIL", "VOICE"]},
                "quietEnabled": True,
                "quietStart": "21:30",
                "quietEnd": "06:15",
                "quietTz": "Africa/Lagos",
                "criticalBypass": False,
                "quietMode": "PUSH",
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["channels"]["WARNING"] == ["EMAIL", "VOICE"]
        assert saved.json()["quietMode"] == "PUSH"
        # Another user's view is untouched.
        other = await client.get("/api/notifications/prefs", headers=owner)
        assert other.json()["quietEnabled"] is False
        for bad in (
            {"quietStart": "9:00"},
            {"quietStart": "25:00"},
            {"quietTz": "Mars/Base"},
            {"channels": {"URGENT": ["PUSH"]}},
            {"channels": {"INFO": ["CARRIER_PIGEON"]}},
            {"quietMode": "SHOUT"},
            {"bogus": 1},
        ):
            r = await client.put("/api/notifications/prefs", headers=member, json=bad)
            assert r.status_code == 422, (bad, r.text)
        same = await client.put(
            "/api/notifications/prefs",
            headers=member,
            json={"quietStart": "08:00", "quietEnd": "08:00"},
        )
        assert same.status_code == 422

    async def test_held_list_is_own_and_paginated(
        self,
        client,
        seeded,
        auth,
        session_factory,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.quiet_hours"])
        member = await _user(session_factory, seeded["member_email"])
        owner = await _user(session_factory, seeded["owner_email"])
        async with session_factory() as session:
            for i in range(3):
                session.add(
                    HeldNotification(
                        org_id=member.org_id,
                        user_id=member.id,
                        severity=SEV.INFO,
                        channel=CH.PUSH,
                        title=f"m{i}",
                        body="b",
                        release_at=at(7),
                    )
                )
            session.add(
                HeldNotification(
                    org_id=owner.org_id,
                    user_id=owner.id,
                    severity=SEV.INFO,
                    channel=CH.PUSH,
                    title="owner's",
                    body="b",
                    release_at=at(7),
                )
            )
            await session.commit()
        headers = await auth(seeded["member_email"])
        first = (await client.get("/api/notifications/held?limit=2", headers=headers)).json()
        assert len(first["items"]) == 2 and first["nextCursor"]
        second = (
            await client.get(
                f"/api/notifications/held?limit=2&cursor={first['nextCursor']}", headers=headers
            )
        ).json()
        titles = [i["title"] for i in first["items"] + second["items"]]
        assert sorted(titles) == ["m0", "m1", "m2"] and second["nextCursor"] is None


# ---------------------------------------------------------------- on-call


async def _schedule(session_factory, org_id, window=300) -> str:  # noqa: ANN001
    async with session_factory() as session:
        row = OnCallSchedule(org_id=org_id, name="Primary", escalate_after_seconds=window)
        session.add(row)
        await session.commit()
        return row.id


async def _shift(session_factory, schedule_id, org_id, user_id, tier, start, end) -> None:  # noqa: ANN001
    async with session_factory() as session:
        session.add(
            OnCallShift(
                schedule_id=schedule_id,
                org_id=org_id,
                user_id=user_id,
                tier=tier,
                starts_at=start,
                ends_at=end,
            )
        )
        await session.commit()


class TestOnCallService:
    async def _setup(self, seeded, session_factory):  # noqa: ANN001, ANN202
        owner = await _user(session_factory, seeded["owner_email"])
        member = await _user(session_factory, seeded["member_email"])
        staff = await _user(session_factory, seeded["staff_email"])
        sid = await _schedule(session_factory, seeded["org_id"])
        now = datetime.now(UTC)
        await _shift(
            session_factory,
            sid,
            owner.org_id,
            member.id,
            0,
            now - timedelta(hours=1),
            now + timedelta(hours=1),
        )
        await _shift(
            session_factory,
            sid,
            owner.org_id,
            staff.id,
            1,
            now - timedelta(hours=1),
            now + timedelta(hours=1),
        )
        return sid, owner, member, staff, now

    async def _page(self, session_factory, dispatcher, sid, now):  # noqa: ANN001, ANN202
        async with session_factory() as session:
            schedule = (
                await session.execute(sa.select(OnCallSchedule).where(OnCallSchedule.id == sid))
            ).scalar_one()
            result = await oncall.create_page(
                session,
                dispatcher,
                schedule,
                severity=SEV.CRITICAL,
                title="Camera down",
                body="Front gate",
                now=now,
            )
            await session.commit()
            return result.page.id

    async def test_rotation_picks_current_shift_only(self, seeded, session_factory) -> None:  # noqa: ANN001
        sid, _, member, _, now = await self._setup(seeded, session_factory)
        async with session_factory() as session:
            assert await oncall.on_call_now(session, sid, now) == (0, [member.id])
            assert await oncall.on_call_now(session, sid, now + timedelta(hours=2)) is None
            assert await oncall.on_call_now(session, sid, now - timedelta(hours=2)) is None
            # Shift end is exclusive.
            assert await oncall.on_call_now(session, sid, now + timedelta(hours=1)) is None
            higher = await oncall.on_call_now(session, sid, now, min_tier=1)
            assert higher is not None and higher[0] == 1

    async def test_page_escalates_then_exhausts_to_admins(
        self,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        sid, owner, member, staff, now = await self._setup(seeded, session_factory)
        pid = await self._page(session_factory, dispatcher, sid, now)
        assert {e[0] for e in senders[CH.PUSH].log} == {member.id}

        async with session_factory() as session:
            assert await oncall.escalate_due(session, dispatcher, now + timedelta(seconds=299)) == 0
        async with session_factory() as session:
            assert await oncall.escalate_due(session, dispatcher, now + timedelta(seconds=301)) == 1
            await session.commit()
        async with session_factory() as session:
            page = (
                await session.execute(sa.select(OnCallPage).where(OnCallPage.id == pid))
            ).scalar_one()
        assert page.tier == 1 and page.status is PageStatus.OPEN and page.escalation_count == 1
        assert staff.id in {e[0] for e in senders[CH.PUSH].log}

        # No tier 2: after another window the page is exhausted and the admins hear about it.
        senders[CH.PUSH].log.clear()
        async with session_factory() as session:
            assert await oncall.escalate_due(session, dispatcher, now + timedelta(seconds=700)) == 1
            await session.commit()
        async with session_factory() as session:
            page = (
                await session.execute(sa.select(OnCallPage).where(OnCallPage.id == pid))
            ).scalar_one()
        assert page.status is PageStatus.EXHAUSTED and page.next_escalation_at is None
        assert owner.id in {e[0] for e in senders[CH.PUSH].log}
        async with session_factory() as session:
            assert await oncall.escalate_due(session, dispatcher, now + timedelta(days=1)) == 0

    async def test_acknowledge_stops_escalation(
        self,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        sid, owner, member, staff, now = await self._setup(seeded, session_factory)
        pid = await self._page(session_factory, dispatcher, sid, now)
        async with session_factory() as session:
            # Somebody who was not paged and is not an admin cannot acknowledge.
            assert not await oncall.acknowledge(
                session, pid, org_id=owner.org_id, user_id="usr_other", is_admin=False
            )
            assert await oncall.acknowledge(
                session, pid, org_id=owner.org_id, user_id=member.id, is_admin=False
            )
            await session.commit()
        async with session_factory() as session:
            assert not await oncall.acknowledge(
                session, pid, org_id=owner.org_id, user_id=member.id, is_admin=False
            )
            assert await oncall.escalate_due(session, dispatcher, now + timedelta(hours=3)) == 0
        async with session_factory() as session:
            page = (
                await session.execute(sa.select(OnCallPage).where(OnCallPage.id == pid))
            ).scalar_one()
        assert page.status is PageStatus.ACKED and page.acked_by_id == member.id
        assert staff.id not in {e[0] for e in senders[CH.PUSH].log}

    async def test_nobody_on_call_notifies_admins_and_starts_exhausted(
        self,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        sid = await _schedule(session_factory, seeded["org_id"])
        owner = await _user(session_factory, seeded["owner_email"])
        pid = await self._page(session_factory, dispatcher, sid, datetime.now(UTC))
        async with session_factory() as session:
            page = (
                await session.execute(sa.select(OnCallPage).where(OnCallPage.id == pid))
            ).scalar_one()
        assert page.status is PageStatus.EXHAUSTED
        assert owner.id in {e[0] for e in senders[CH.PUSH].log}

    async def test_two_workers_cannot_escalate_the_same_page(
        self,
        seeded,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        sid, _, _, staff, now = await self._setup(seeded, session_factory)
        await self._page(session_factory, dispatcher, sid, now)
        late = now + timedelta(seconds=400)
        async with session_factory() as a, session_factory() as b:
            first = await oncall.escalate_due(a, dispatcher, late)
            await a.commit()
            second = await oncall.escalate_due(b, dispatcher, late)
        assert (first, second) == (1, 0)
        assert [e[0] for e in senders[CH.PUSH].log].count(staff.id) == 1


class TestOnCallApi:
    async def test_flag_roles_scoping_and_validation(
        self,
        client,
        seeded,
        auth,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        intruder = await auth(seeded["intruder_email"])
        assert (await client.get("/api/oncall/schedules", headers=owner)).status_code == 404
        await set_flags(client, session_factory, ["feature.oncall"])

        created = await client.post(
            "/api/oncall/schedules",
            headers=owner,
            json={"name": "Night watch", "timezone": "Africa/Lagos", "escalateAfterSeconds": 120},
        )
        assert created.status_code == 201, created.text
        sid = created.json()["id"]
        assert (
            await client.post("/api/oncall/schedules", headers=member, json={"name": "x"})
        ).status_code == 403
        assert (
            await client.post(
                "/api/oncall/schedules", headers=owner, json={"name": "x", "timezone": "Nope/Zone"}
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/oncall/schedules",
                headers=owner,
                json={"name": "x", "escalateAfterSeconds": 5},
            )
        ).status_code == 422

        # Other organisations see nothing and cannot touch it.
        assert (await client.get("/api/oncall/schedules", headers=intruder)).json()["items"] == []
        assert (
            await client.patch(f"/api/oncall/schedules/{sid}", headers=intruder, json={"name": "z"})
        ).status_code == 404
        assert (
            await client.get(f"/api/oncall/schedules/{sid}/shifts", headers=intruder)
        ).status_code == 404

        user = await _user(session_factory, seeded["member_email"])
        outsider = await _user(session_factory, seeded["intruder_email"])
        now = datetime.now(UTC)
        window = {
            "startsAt": (now - timedelta(hours=1)).isoformat(),
            "endsAt": (now + timedelta(hours=1)).isoformat(),
        }
        ok = await client.post(
            f"/api/oncall/schedules/{sid}/shifts",
            headers=owner,
            json={"userId": user.id, "tier": 0, **window},
        )
        assert ok.status_code == 201, ok.text
        for bad in (
            {"userId": outsider.id, **window},
            {"userId": user.id, "startsAt": window["endsAt"], "endsAt": window["startsAt"]},
            {"userId": user.id, "tier": 9, **window},
            {
                "userId": user.id,
                "startsAt": now.isoformat(),
                "endsAt": (now + timedelta(days=400)).isoformat(),
            },
        ):
            r = await client.post(f"/api/oncall/schedules/{sid}/shifts", headers=owner, json=bad)
            assert r.status_code == 422, (bad, r.text)
        assert (
            await client.post(
                f"/api/oncall/schedules/{sid}/shifts",
                headers=member,
                json={"userId": user.id, **window},
            )
        ).status_code == 403

        current = (await client.get(f"/api/oncall/schedules/{sid}/current", headers=member)).json()
        assert current["tier"] == 0 and [u["id"] for u in current["users"]] == [user.id]

    async def test_lists_are_cursor_paginated(
        self,
        client,
        seeded,
        auth,
        session_factory,
        dispatcher,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.oncall"])
        owner = await auth(seeded["owner_email"])
        for i in range(3):
            r = await client.post("/api/oncall/schedules", headers=owner, json={"name": f"s{i}"})
            assert r.status_code == 201
        page1 = (await client.get("/api/oncall/schedules?limit=2", headers=owner)).json()
        assert len(page1["items"]) == 2 and page1["nextCursor"]
        page2 = (
            await client.get(
                f"/api/oncall/schedules?limit=2&cursor={page1['nextCursor']}", headers=owner
            )
        ).json()
        assert len(page2["items"]) == 1 and page2["nextCursor"] is None
        assert (
            await client.get("/api/oncall/schedules?cursor=garbage", headers=owner)
        ).status_code == 400

    async def test_manual_page_ack_flow_and_audit(
        self,
        client,
        seeded,
        auth,
        session_factory,
        dispatcher,
        senders,  # noqa: ANN001
    ) -> None:
        await set_flags(client, session_factory, ["feature.oncall"])
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        sid = await _schedule(session_factory, seeded["org_id"])
        user = await _user(session_factory, seeded["member_email"])
        now = datetime.now(UTC)
        await _shift(
            session_factory,
            sid,
            user.org_id,
            user.id,
            0,
            now - timedelta(hours=1),
            now + timedelta(hours=1),
        )

        forbidden = await client.post(
            "/api/oncall/pages",
            headers=member,
            json={"scheduleId": sid, "title": "t", "body": "b"},
        )
        assert forbidden.status_code == 403
        created = await client.post(
            "/api/oncall/pages",
            headers=owner,
            json={
                "scheduleId": sid,
                "title": "Test",
                "body": "Please ack",
                "path": "https://evil.example",
            },
        )
        assert created.status_code == 201, created.text
        page = created.json()
        assert page["url"] is None  # an absolute URL is never stored
        assert page["notifiedUserIds"] == [user.id] and page["status"] == "OPEN"
        assert senders[CH.PUSH].log[0][0] == user.id

        listed = (await client.get("/api/oncall/pages?status=OPEN", headers=member)).json()
        assert [p["id"] for p in listed["items"]] == [page["id"]]
        ack = await client.post(f"/api/oncall/pages/{page['id']}/ack", headers=member)
        assert ack.status_code == 200
        again = await client.post(f"/api/oncall/pages/{page['id']}/ack", headers=member)
        assert again.status_code == 404
        done = (await client.get("/api/oncall/pages?status=ACKED", headers=member)).json()
        assert done["items"][0]["ackedById"] == user.id
        async with session_factory() as session:
            actions = (
                (
                    await session.execute(
                        sa.text("SELECT action FROM audit_logs WHERE action LIKE 'oncall.%'")
                    )
                )
                .scalars()
                .all()
            )
        assert "oncall.page_created" in actions and "oncall.page_acknowledged" in actions
