"""Phase 5 accounts: invites, password reset, email verification, two-factor, WS tickets."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
import sqlalchemy as sa
from httpx import AsyncClient
from visionpilot_core.crypto import sha256_hex

from app.models import OneTimeToken, RecoveryCode, RefreshToken, User
from app.routers.account import decode_ws_ticket
from app.services import totp
from app.services.email import FakeEmailSender
from app.services.flags import ensure_defaults

STRONG = "a-much-longer-passphrase"


async def _flags(client: AsyncClient, session_factory, keys: list[str], on: bool = True) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = :v WHERE key = :k"),
                {"v": 1 if on else 0, "k": key},
            )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@pytest.fixture
def mailbox(client: AsyncClient) -> FakeEmailSender:
    fake = FakeEmailSender()
    client._app.state.email_sender = fake  # type: ignore[attr-defined]
    return fake


def _token(mailbox: FakeEmailSender, index: int = -1) -> str:
    match = re.search(r"#token=(\S+)", mailbox.sent[index].text)
    assert match, mailbox.sent[index].text
    return match.group(1)


async def _expire(session_factory, raw: str) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await session.execute(
            sa.update(OneTimeToken)
            .where(OneTimeToken.token_hash == sha256_hex(raw))
            .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.commit()


# ------------------------------------------------------------------ TOTP primitives


class TestTotp:
    def test_matches_rfc6238_vector(self) -> None:
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # ASCII "12345678901234567890"
        assert totp.code_at(secret, at=59) == "287082"
        assert totp.verify(secret, "287082", at=59) == 1

    def test_rejects_replay_and_out_of_window(self) -> None:
        secret = totp.generate_secret()
        now = 1_700_000_000.0
        code = totp.code_at(secret, at=now)
        step = totp.verify(secret, code, at=now)
        assert step is not None
        assert totp.verify(secret, code, last_step=step, at=now) is None
        assert totp.verify(secret, code, at=now + 300) is None
        assert totp.verify(secret, "abc123", at=now) is None

    def test_recovery_codes_are_distinct_and_hash_normalised(self) -> None:
        codes = totp.generate_recovery_codes()
        assert len(set(codes)) == totp.RECOVERY_CODE_COUNT
        assert totp.hash_recovery_code(codes[0]) == totp.hash_recovery_code(
            codes[0].upper().replace("-", " ")
        )


# ------------------------------------------------------------------ invites


class TestInvites:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.invites"])

    async def _invite(self, client, headers, email="new@demo.test", role="MEMBER"):  # noqa: ANN001, ANN202
        return await client.post(
            "/api/invites", headers=headers, json={"email": email, "role": role}
        )

    async def test_flag_off_hides_routes(
        self, client, seeded, auth, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.invites"], on=False)
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/invites", headers=headers)).status_code == 404
        response = await client.post(
            "/api/auth/invites/accept", json={"token": "x" * 30, "password": STRONG}
        )
        assert response.status_code == 404

    async def test_token_is_hashed_bound_to_role_and_emailed(
        self, client, seeded, auth, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        response = await self._invite(client, headers, role="ADMIN")
        assert response.status_code == 201, response.text
        raw = _token(mailbox)
        assert mailbox.sent[0].to == "new@demo.test"
        async with session_factory() as session:
            row = (await session.execute(sa.select(OneTimeToken))).scalar_one()
        assert row.token_hash == sha256_hex(raw)
        assert raw not in repr(row.__dict__)
        assert row.role.value == "ADMIN"
        ttl = row.expires_at.replace(tzinfo=UTC) - row.created_at.replace(tzinfo=UTC)
        assert timedelta(days=6, hours=23) < ttl <= timedelta(days=7, minutes=1)

    async def test_accept_creates_verified_user_with_role_and_is_single_use(
        self, client, seeded, auth, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await self._invite(client, headers, role="ADMIN")
        raw = _token(mailbox)
        body = {"token": raw, "password": STRONG, "name": "Newbie"}
        assert (await client.post("/api/auth/invites/accept", json=body)).status_code == 200
        async with session_factory() as session:
            user = (
                await session.execute(sa.select(User).where(User.email == "new@demo.test"))
            ).scalar_one()
        assert user.role.value == "ADMIN"
        assert user.org_id == seeded["org_id"]
        assert user.email_verified_at is not None
        again = await client.post("/api/auth/invites/accept", json=body)
        assert again.status_code == 400
        login = await client.post(
            "/api/auth/login", json={"email": "new@demo.test", "password": STRONG}
        )
        assert login.status_code == 200

    async def test_expired_invite_is_rejected(
        self, client, seeded, auth, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await self._invite(client, headers)
        raw = _token(mailbox)
        await _expire(session_factory, raw)
        response = await client.post(
            "/api/auth/invites/accept", json={"token": raw, "password": STRONG}
        )
        assert response.status_code == 400

    async def test_weak_password_does_not_burn_the_invite(
        self, client, seeded, auth, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await self._invite(client, headers)
        raw = _token(mailbox)
        weak = await client.post(
            "/api/auth/invites/accept", json={"token": raw, "password": "short"}
        )
        assert weak.status_code == 400
        ok = await client.post("/api/auth/invites/accept", json={"token": raw, "password": STRONG})
        assert ok.status_code == 200

    async def test_roles_and_scoping(self, client, seeded, auth, mailbox) -> None:  # noqa: ANN001
        member = await auth(seeded["member_email"])
        assert (await self._invite(client, member)).status_code == 403
        owner = await auth(seeded["owner_email"])
        # Staff is an ADMIN and cannot hand out OWNER.
        staff = await auth(seeded["staff_email"])
        assert (await self._invite(client, staff, role="OWNER")).status_code == 403
        assert (await self._invite(client, owner, role="OWNER")).status_code == 201

    async def test_list_is_paginated_org_scoped_and_revocable(
        self, client, seeded, auth, mailbox
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        other = await auth(seeded["intruder_email"])
        for i in range(3):
            await self._invite(client, owner, email=f"p{i}@demo.test")
        await self._invite(client, other, email="x@other.test")
        first = (await client.get("/api/invites?limit=2", headers=owner)).json()
        assert len(first["items"]) == 2 and first["nextCursor"]
        second = (
            await client.get(f"/api/invites?limit=2&cursor={first['nextCursor']}", headers=owner)
        ).json()
        assert len(second["items"]) == 1 and second["nextCursor"] is None
        ids = {i["id"] for i in first["items"] + second["items"]}
        assert all(i["email"].endswith("@demo.test") for i in first["items"] + second["items"])
        # The other org cannot revoke ours.
        assert (
            await client.delete(f"/api/invites/{next(iter(ids))}", headers=other)
        ).status_code == 404
        target = first["items"][0]["id"]
        assert (await client.delete(f"/api/invites/{target}", headers=owner)).status_code == 200
        revoked_email = first["items"][0]["email"]
        index = next(n for n, m in enumerate(mailbox.sent) if m.to == revoked_email)
        accept = await client.post(
            "/api/auth/invites/accept", json={"token": _token(mailbox, index), "password": STRONG}
        )
        assert accept.status_code == 400
        listed = (await client.get("/api/invites?limit=10", headers=owner)).json()["items"]
        assert [i["status"] for i in listed if i["id"] == target] == ["used"]


# ------------------------------------------------------------------ password reset


class TestPasswordReset:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.password_reset"])

    async def test_same_response_for_known_and_unknown(self, client, seeded, mailbox) -> None:  # noqa: ANN001
        known = await client.post(
            "/api/auth/password-reset/request", json={"email": seeded["owner_email"]}
        )
        unknown = await client.post(
            "/api/auth/password-reset/request", json={"email": "nobody@nowhere.test"}
        )
        assert (known.status_code, known.json()) == (unknown.status_code, unknown.json())
        assert [m.to for m in mailbox.sent] == [seeded["owner_email"]]

    async def test_mail_failure_does_not_change_the_response(self, client, seeded, mailbox) -> None:  # noqa: ANN001
        mailbox.fail = True
        response = await client.post(
            "/api/auth/password-reset/request", json={"email": seeded["owner_email"]}
        )
        assert response.status_code == 200

    async def test_token_valid_30_minutes_single_use_and_revokes_sessions(
        self, client, seeded, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        login = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        old_refresh = login.json()["refreshToken"]
        await client.post("/api/auth/password-reset/request", json={"email": seeded["owner_email"]})
        raw = _token(mailbox)
        async with session_factory() as session:
            row = (await session.execute(sa.select(OneTimeToken))).scalar_one()
            assert row.token_hash == sha256_hex(raw)
            ttl = row.expires_at.replace(tzinfo=UTC) - row.created_at.replace(tzinfo=UTC)
        assert timedelta(minutes=29) < ttl <= timedelta(minutes=30, seconds=5)

        done = await client.post(
            "/api/auth/password-reset/confirm", json={"token": raw, "password": STRONG}
        )
        assert done.status_code == 200
        reuse = await client.post(
            "/api/auth/password-reset/confirm", json={"token": raw, "password": STRONG + "x"}
        )
        assert reuse.status_code == 400
        # All sessions are gone.
        refreshed = await client.post("/api/auth/refresh", json={"refreshToken": old_refresh})
        assert refreshed.status_code == 401
        async with session_factory() as session:
            live = (
                await session.execute(
                    sa.select(sa.func.count())
                    .select_from(RefreshToken)
                    .where(RefreshToken.revoked_at.is_(None))
                )
            ).scalar_one()
        assert live == 0
        bad = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        assert bad.status_code == 401
        good = await client.post(
            "/api/auth/login", json={"email": seeded["owner_email"], "password": STRONG}
        )
        assert good.status_code == 200

    async def test_expired_token_and_newer_request_supersedes(
        self, client, seeded, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        for _ in range(2):
            await client.post(
                "/api/auth/password-reset/request", json={"email": seeded["owner_email"]}
            )
        first, second = _token(mailbox, 0), _token(mailbox, 1)
        stale = await client.post(
            "/api/auth/password-reset/confirm", json={"token": first, "password": STRONG}
        )
        assert stale.status_code == 400
        await _expire(session_factory, second)
        late = await client.post(
            "/api/auth/password-reset/confirm", json={"token": second, "password": STRONG}
        )
        assert late.status_code == 400

    async def test_other_purpose_token_is_refused(
        self, client, seeded, auth, mailbox, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.email_verification"])
        headers = await auth(seeded["member_email"])
        await client.post("/api/auth/email-verification/send", headers=headers)
        verify_token = _token(mailbox)
        response = await client.post(
            "/api/auth/password-reset/confirm", json={"token": verify_token, "password": STRONG}
        )
        assert response.status_code == 400

    async def test_mail_volume_per_address_is_capped(self, client, seeded, mailbox) -> None:  # noqa: ANN001
        for _ in range(6):
            await client.post(
                "/api/auth/password-reset/request", json={"email": seeded["owner_email"]}
            )
        assert len(mailbox.sent) == 3


# ------------------------------------------------------------------ email verification


class TestEmailVerification:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.email_verification"])

    async def _trigger(self, client, seeded, headers) -> str:  # noqa: ANN001
        created = await client.post(
            "/api/triggers",
            headers=headers,
            json={
                "sourceId": seeded["source_id"],
                "name": "Intrusion",
                "presetId": "person_in_zone",
                "zoneIds": [],
            },
        )
        return created.json()["id"]

    async def test_unverified_cannot_add_message_actions_until_verified(
        self, client, seeded, auth, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        trigger_id = await self._trigger(client, seeded, headers)
        payload = {"type": "EMAIL", "config": {"recipients": ["a@example.com"]}}
        blocked = await client.post(
            f"/api/triggers/{trigger_id}/actions", headers=headers, json=payload
        )
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "email_unverified"

        assert (
            await client.post("/api/auth/email-verification/send", headers=headers)
        ).status_code == 200
        raw = _token(mailbox)
        confirm = await client.post("/api/auth/email-verification/confirm", json={"token": raw})
        assert confirm.status_code == 200
        allowed = await client.post(
            f"/api/triggers/{trigger_id}/actions", headers=headers, json=payload
        )
        assert allowed.status_code == 201, allowed.text
        me = (await client.get("/api/auth/me", headers=headers)).json()
        assert me["emailVerified"] is True

    async def test_enabling_an_existing_message_action_is_also_gated(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        trigger_id = await self._trigger(client, seeded, headers)
        await _flags(client, session_factory, ["feature.email_verification"], on=False)
        created = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "EMAIL", "config": {"recipients": ["a@example.com"]}, "enabled": False},
        )
        assert created.status_code == 201
        await _flags(client, session_factory, ["feature.email_verification"], on=True)
        enable = await client.patch(
            f"/api/triggers/{trigger_id}/actions/{created.json()['id']}",
            headers=headers,
            json={"enabled": True},
        )
        assert enable.status_code == 403

    async def test_flag_off_leaves_actions_unchanged(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.email_verification"], on=False)
        headers = await auth(seeded["owner_email"])
        trigger_id = await self._trigger(client, seeded, headers)
        response = await client.post(
            f"/api/triggers/{trigger_id}/actions",
            headers=headers,
            json={"type": "EMAIL", "config": {"recipients": ["a@example.com"]}},
        )
        assert response.status_code == 201

    async def test_token_single_use_and_expiring(
        self, client, seeded, auth, session_factory, mailbox
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await client.post("/api/auth/email-verification/send", headers=headers)
        raw = _token(mailbox)
        assert (
            await client.post("/api/auth/email-verification/confirm", json={"token": raw})
        ).status_code == 200
        assert (
            await client.post("/api/auth/email-verification/confirm", json={"token": raw})
        ).status_code == 400

        other = await auth(seeded["member_email"])
        await client.post("/api/auth/email-verification/send", headers=other)
        stale = _token(mailbox)
        await _expire(session_factory, stale)
        assert (
            await client.post("/api/auth/email-verification/confirm", json={"token": stale})
        ).status_code == 400


# ------------------------------------------------------------------ two-factor


async def _enrol(client, headers) -> tuple[str, list[str]]:  # noqa: ANN001
    started = await client.post("/api/auth/2fa/enrol", headers=headers)
    assert started.status_code == 200, started.text
    secret = started.json()["secret"]
    assert started.json()["otpauthUri"].startswith("otpauth://totp/")
    confirmed = await client.post(
        "/api/auth/2fa/confirm", headers=headers, json={"code": totp.code_at(secret)}
    )
    assert confirmed.status_code == 200, confirmed.text
    return secret, confirmed.json()["recoveryCodes"]


class TestTwoFactor:
    @pytest.fixture(autouse=True)
    async def _on(self, client, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.two_factor"])

    async def _login(self, client, seeded, email, **extra):  # noqa: ANN001, ANN202
        return await client.post(
            "/api/auth/login", json={"email": email, "password": seeded["password"], **extra}
        )

    async def test_enrolment_needs_a_confirming_code(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        await client.post("/api/auth/2fa/enrol", headers=headers)
        bad = await client.post("/api/auth/2fa/confirm", headers=headers, json={"code": "000000"})
        assert bad.status_code == 400
        async with session_factory() as session:
            user = (
                await session.execute(sa.select(User).where(User.email == seeded["member_email"]))
            ).scalar_one()
        assert user.totp_enabled_at is None
        # The secret is encrypted at rest, never the base32 secret itself.
        assert user.totp_secret_encrypted and ":" in user.totp_secret_encrypted
        # Without confirmation, sign-in does not ask for a code.
        assert (await self._login(client, seeded, seeded["member_email"])).status_code == 200

    async def test_login_requires_a_valid_unreplayed_code(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        secret, _ = await _enrol(client, headers)
        missing = await self._login(client, seeded, seeded["member_email"])
        assert missing.status_code == 401
        assert missing.json()["detail"]["code"] == "two_factor_required"
        wrong = await self._login(client, seeded, seeded["member_email"], totpCode="000000")
        assert wrong.status_code == 401
        assert wrong.json()["detail"]["code"] == "two_factor_invalid"
        # The confirming code was already spent at enrolment, so it cannot be replayed.
        replay = await self._login(
            client, seeded, seeded["member_email"], totpCode=totp.code_at(secret)
        )
        assert replay.status_code == 401
        # A code from the next step is inside the allowed window and works once.
        later = totp.code_at(secret, at=datetime.now(UTC).timestamp() + 30)
        ok = await self._login(client, seeded, seeded["member_email"], totpCode=later)
        assert ok.status_code == 200
        assert ok.json()["user"]["twoFactorEnabled"] is True
        again = await self._login(client, seeded, seeded["member_email"], totpCode=later)
        assert again.status_code == 401

    async def test_recovery_codes_are_hashed_and_single_use(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        _, codes = await _enrol(client, headers)
        assert len(codes) == 10
        async with session_factory() as session:
            stored = (await session.execute(sa.select(RecoveryCode.code_hash))).scalars().all()
        assert len(stored) == 10
        assert not set(stored) & set(codes)
        assert set(stored) == {totp.hash_recovery_code(c) for c in codes}
        first = await self._login(client, seeded, seeded["member_email"], recoveryCode=codes[0])
        assert first.status_code == 200
        reused = await self._login(client, seeded, seeded["member_email"], recoveryCode=codes[0])
        assert reused.status_code == 401
        other = await self._login(client, seeded, seeded["member_email"], recoveryCode=codes[1])
        assert other.status_code == 200

    async def test_admin_roles_must_enrol_before_using_the_api(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        blocked = await client.get("/api/triggers", headers=headers)
        assert blocked.status_code == 403
        assert blocked.json()["detail"]["code"] == "two_factor_enrolment_required"
        me = await client.get("/api/auth/me", headers=headers)
        assert me.json()["twoFactorRequired"] is True
        await _enrol(client, headers)
        assert (await client.get("/api/triggers", headers=headers)).status_code == 200
        # Members are not forced.
        member = await auth(seeded["member_email"])
        assert (await client.get("/api/triggers", headers=member)).status_code == 200

    async def test_admin_cannot_disable_but_member_can(self, client, seeded, auth) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        await _enrol(client, owner)
        refused = await client.post(
            "/api/auth/2fa/disable", headers=owner, json={"password": seeded["password"]}
        )
        assert refused.status_code == 403

        member = await auth(seeded["member_email"])
        secret, _ = await _enrol(client, member)
        wrong = await client.post(
            "/api/auth/2fa/disable",
            headers=member,
            json={"password": "nope-nope-nope", "code": "000000"},
        )
        assert wrong.status_code == 403
        ok = await client.post(
            "/api/auth/2fa/disable",
            headers=member,
            json={
                "password": seeded["password"],
                "code": totp.code_at(secret, at=datetime.now(UTC).timestamp() + 30),
            },
        )
        assert ok.status_code == 200, ok.text
        assert (await self._login(client, seeded, seeded["member_email"])).status_code == 200


# ------------------------------------------------------------------ cookie session support


class TestWsTicket:
    async def test_ticket_is_short_lived_and_not_a_bearer_token(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        response = await client.post("/api/auth/ws-ticket", headers=headers)
        assert response.status_code == 200
        body = response.json()
        assert body["expiresIn"] <= 60
        claims = decode_ws_ticket(body["ticket"])
        assert claims["org"] == seeded["org_id"]
        as_bearer = await client.get(
            "/api/auth/me", headers={"Authorization": f"Bearer {body['ticket']}"}
        )
        assert as_bearer.status_code == 401

    async def test_requires_auth_and_respects_the_flag(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        assert (await client.post("/api/auth/ws-ticket")).status_code == 401
        headers = await auth(seeded["member_email"])
        await _flags(client, session_factory, ["feature.cookie_sessions"], on=False)
        assert (await client.post("/api/auth/ws-ticket", headers=headers)).status_code == 404

    async def test_socket_accepts_a_ticket_once(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        ticket = (await client.post("/api/auth/ws-ticket", headers=headers)).json()["ticket"]
        realtime = client._app.state.realtime  # type: ignore[attr-defined]
        realtime.server.save_session = AsyncMock()
        realtime.server.enter_room = AsyncMock()
        connect = realtime.server.handlers["/live"]["connect"]
        assert await connect("sid1", {}, {"ticket": ticket}) is True
        assert await connect("sid2", {}, {"ticket": ticket}) is False
        assert await connect("sid3", {}, {"ticket": "junk"}) is False
        assert await connect("sid4", {}, {}) is False
        realtime.server.enter_room.assert_awaited_once()


class TestTokenPrune:
    async def test_old_tokens_are_pruned_and_fresh_ones_kept(self, seeded, session_factory) -> None:  # noqa: ANN001
        from visionpilot_core.enums import TokenPurpose

        from app.services.sweeps import Sweeps

        now = datetime.now(UTC)
        async with session_factory() as session:
            for name, expires in (("old", now - timedelta(days=30)), ("new", now)):
                session.add(
                    OneTimeToken(
                        purpose=TokenPurpose.EMAIL_VERIFY,
                        token_hash=sha256_hex(name),
                        org_id=seeded["org_id"],
                        expires_at=expires,
                    )
                )
            await session.commit()
        await Sweeps(None).prune_account_tokens()  # type: ignore[arg-type]
        async with session_factory() as session:
            left = (await session.execute(sa.select(OneTimeToken.token_hash))).scalars().all()
        assert left == [sha256_hex("new")]
