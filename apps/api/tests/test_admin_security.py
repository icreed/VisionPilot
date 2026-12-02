"""FEAT-003B: admin roles, impersonation, admin views and CSV export, refresh families, breached
passwords, credential key ids, audit request ids and the Socket.IO Redis adapter hook."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from visionpilot_core import crypto
from visionpilot_core.crypto import decrypt_secret, encrypt_secret
from visionpilot_core.enums import PlatformRole, SourceKind, SourceStatus

from app.models import (
    ApiKey,
    AuditLog,
    CameraSource,
    ImpersonationSession,
    RefreshToken,
    User,
)
from app.realtime import build_client_manager
from app.security import hash_password
from app.services import breached, totp
from app.services.email import FakeEmailSender
from app.services.flags import ensure_defaults

TEST_KEY = "00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"

OTHER_KEY = "ff" * 32


async def _flags(client, session_factory, keys: list[str], on: bool = True) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        for key in keys:
            await session.execute(
                sa.text("UPDATE feature_flags SET enabled = :v WHERE key = :k"),
                {"v": 1 if on else 0, "k": key},
            )
        await session.commit()
    client._app.state.flags.invalidate()


async def _enrol(session_factory, email: str) -> str:  # noqa: ANN001
    secret = totp.generate_secret()
    async with session_factory() as session:
        user = (await session.execute(sa.select(User).where(User.email == email))).scalar_one()
        user.totp_secret_encrypted = encrypt_secret(secret, TEST_KEY)
        user.totp_enabled_at = datetime.now(UTC)
        await session.commit()
    return secret


async def _make_user(session_factory, org_id: str, email: str, role: PlatformRole) -> None:  # noqa: ANN001
    from visionpilot_core.enums import UserRole

    async with session_factory() as session:
        session.add(
            User(
                org_id=org_id,
                email=email,
                password_hash=hash_password("correct-horse"),
                role=UserRole.MEMBER,
                platform_role=role,
            )
        )
        await session.commit()


async def _user_id(session_factory, email: str) -> str:  # noqa: ANN001
    async with session_factory() as session:
        return (await session.execute(sa.select(User.id).where(User.email == email))).scalar_one()


async def _audit(session_factory, action: str) -> list[AuditLog]:  # noqa: ANN001
    async with session_factory() as session:
        return list(
            (await session.execute(sa.select(AuditLog).where(AuditLog.action == action)))
            .scalars()
            .all()
        )


# ------------------------------------------------------------------ credential key ids


class TestKeyIds:
    @pytest.fixture(autouse=True)
    def _keyring(self):  # noqa: ANN202
        yield
        crypto.configure_keyring(crypto.DEFAULT_KEY_ID, {})

    def test_new_ciphertext_carries_key_id_and_round_trips(self) -> None:
        payload = encrypt_secret("rtsp://x", TEST_KEY)
        assert crypto.key_id_of(payload) == "k1"
        assert decrypt_secret(payload, TEST_KEY) == "rtsp://x"

    def test_legacy_untagged_payload_still_decrypts_and_needs_rewrite(self) -> None:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        iv = b"\x01" * 12
        legacy = f"{iv.hex()}:{AESGCM(bytes.fromhex(TEST_KEY)).encrypt(iv, b'old', None).hex()}"
        assert crypto.key_id_of(legacy) is None
        assert decrypt_secret(legacy, TEST_KEY) == "old"
        assert crypto.needs_reencryption(legacy)
        upgraded = crypto.reencrypt_secret(legacy, TEST_KEY)
        assert crypto.key_id_of(upgraded) == "k1"
        assert decrypt_secret(upgraded, TEST_KEY) == "old"

    def test_rotation_keeps_old_rows_readable_until_reencrypted(self) -> None:
        old = encrypt_secret("secret", TEST_KEY)
        crypto.configure_keyring("k2", {"k1": TEST_KEY})
        # Active key is now OTHER_KEY (what callers pass), old rows use the retired k1 key.
        assert decrypt_secret(old, OTHER_KEY) == "secret"
        assert crypto.needs_reencryption(old)
        fresh = crypto.reencrypt_secret(old, OTHER_KEY)
        assert crypto.key_id_of(fresh) == "k2"
        assert decrypt_secret(fresh, OTHER_KEY) == "secret"
        # Once k1 is dropped from the keyring the old payload is unreadable, the new one is not.
        crypto.configure_keyring("k2", {})
        with pytest.raises(crypto.SecretDecryptionError):
            decrypt_secret(old, OTHER_KEY)
        assert decrypt_secret(fresh, OTHER_KEY) == "secret"

    def test_key_id_is_authenticated(self) -> None:
        payload = encrypt_secret("secret", TEST_KEY)
        forged = payload.replace("k1~", "kX~", 1)
        with pytest.raises(crypto.SecretDecryptionError):
            decrypt_secret(forged, TEST_KEY)

    def test_bad_key_id_rejected(self) -> None:
        with pytest.raises(crypto.KeyConfigurationError):
            crypto.configure_keyring("bad id!", {})


# ------------------------------------------------------------------ refresh token families


class TestRefreshFamily:
    @pytest.fixture(autouse=True)
    def _no_grace(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # The reuse tests replay a token instantly, which the leeway would (rightly) forgive.
        from app.config import get_settings

        monkeypatch.setattr(get_settings(), "REFRESH_REUSE_GRACE_SECONDS", 0)

    async def _login(self, client, seeded) -> str:  # noqa: ANN001
        r = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        return r.json()["refreshToken"]

    async def test_reuse_revokes_the_whole_family(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        first = await self._login(client, seeded)
        second = (await client.post("/api/auth/refresh", json={"refreshToken": first})).json()[
            "refreshToken"
        ]
        third = (await client.post("/api/auth/refresh", json={"refreshToken": second})).json()[
            "refreshToken"
        ]
        # An attacker replays the first, already-rotated token.
        replay = await client.post("/api/auth/refresh", json={"refreshToken": first})
        assert replay.status_code == 401
        # The newest legitimate token of the family is dead too.
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": third})
        ).status_code == 401
        async with session_factory() as session:
            rows = (await session.execute(sa.select(RefreshToken))).scalars().all()
        assert len({r.family_id for r in rows}) == 1
        assert all(r.revoked_at is not None for r in rows)

    async def test_other_logins_are_not_affected(self, client, seeded) -> None:  # noqa: ANN001
        mine = await self._login(client, seeded)
        other_device = await self._login(client, seeded)
        rotated = (await client.post("/api/auth/refresh", json={"refreshToken": mine})).json()
        await client.post("/api/auth/refresh", json={"refreshToken": mine})  # reuse
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": rotated["refreshToken"]})
        ).status_code == 401
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": other_device})
        ).status_code == 200

    async def test_unknown_token_does_not_revoke_anything(self, client, seeded) -> None:  # noqa: ANN001
        token = await self._login(client, seeded)
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": "nope" * 20})
        ).status_code == 401
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": token})
        ).status_code == 200


class TestRefreshGraceWindow:
    async def _login(self, client, seeded) -> str:  # noqa: ANN001
        r = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        return r.json()["refreshToken"]

    async def test_two_tabs_refreshing_with_one_cookie_both_stay_signed_in(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        first = await self._login(client, seeded)
        winner = await client.post("/api/auth/refresh", json={"refreshToken": first})
        loser = await client.post("/api/auth/refresh", json={"refreshToken": first})
        assert winner.status_code == 200 and loser.status_code == 200
        for r in (winner, loser):
            token = r.json()["refreshToken"]
            assert (
                await client.post("/api/auth/refresh", json={"refreshToken": token})
            ).status_code == 200
        async with session_factory() as session:
            rows = (await session.execute(sa.select(RefreshToken))).scalars().all()
        assert len({r.family_id for r in rows}) == 1

    async def test_reuse_after_the_window_still_revokes_the_family(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        first = await self._login(client, seeded)
        second = (await client.post("/api/auth/refresh", json={"refreshToken": first})).json()[
            "refreshToken"
        ]
        async with session_factory() as session:
            await session.execute(
                sa.update(RefreshToken)
                .where(RefreshToken.revoked_at.is_not(None))
                .values(revoked_at=datetime.now(UTC) - timedelta(minutes=5))
            )
            await session.commit()
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": first})
        ).status_code == 401
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": second})
        ).status_code == 401

    async def test_logged_out_token_gets_no_leeway(self, client, seeded) -> None:  # noqa: ANN001
        token = await self._login(client, seeded)
        await client.post("/api/auth/logout", json={"refreshToken": token})
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": token})
        ).status_code == 401

    async def test_logout_with_a_live_sibling_gets_no_leeway(self, client, seeded) -> None:  # noqa: ANN001
        first = await self._login(client, seeded)
        winner = (await client.post("/api/auth/refresh", json={"refreshToken": first})).json()
        loser = (await client.post("/api/auth/refresh", json={"refreshToken": first})).json()
        await client.post("/api/auth/logout", json={"refreshToken": winner["refreshToken"]})
        for token in (first, winner["refreshToken"], loser["refreshToken"]):
            assert (
                await client.post("/api/auth/refresh", json={"refreshToken": token})
            ).status_code == 401

    async def test_repeated_replays_are_capped(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        first = await self._login(client, seeded)
        codes = [
            (await client.post("/api/auth/refresh", json={"refreshToken": first})).status_code
            for _ in range(4)
        ]
        # The winner plus two replays succeed; the next replay is treated as reuse.
        assert codes == [200, 200, 200, 401]
        async with session_factory() as session:
            live = (
                await session.scalars(
                    sa.select(RefreshToken).where(RefreshToken.revoked_at.is_(None))
                )
            ).all()
        assert live == []


# ------------------------------------------------------------------ breached passwords


class TestBreachedPasswords:
    async def test_k_anonymity_lookup(self, tmp_path) -> None:  # noqa: ANN001
        digest = breached.sha1_hex("password-in-list-1")
        path = tmp_path / "list.txt"
        path.write_text(f"{digest}:42\n{'0' * 40}\nnot-a-hash\n")
        provider = breached.FileRangeProvider(str(path))
        assert await breached.is_breached(provider, "password-in-list-1")
        assert not await breached.is_breached(provider, "another-fine-password")
        # Only the five character prefix is needed to ask.
        assert digest[5:] in await provider.suffixes(digest[:5])

    async def test_invite_with_breached_password_is_refused_without_burning_token(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(
            client, session_factory, ["feature.invites", "feature.breached_password_check"]
        )
        mailbox = FakeEmailSender()
        client._app.state.email_sender = mailbox
        client._app.state.breached_password_checker = breached.StaticRangeProvider(
            ["hunter2-hunter2-hunter2"]
        )
        headers = await auth(seeded["owner_email"])
        await client.post(
            "/api/invites", headers=headers, json={"email": "new@demo.test", "role": "MEMBER"}
        )
        match = re.search(r"#token=(\S+)", mailbox.sent[0].text)
        assert match
        token = match.group(1)
        bad = await client.post(
            "/api/auth/invites/accept", json={"token": token, "password": "hunter2-hunter2-hunter2"}
        )
        assert bad.status_code == 400
        assert "breached" in bad.text
        good = await client.post(
            "/api/auth/invites/accept",
            json={"token": token, "password": "a-much-longer-passphrase"},
        )
        assert good.status_code == 200, good.text

    async def test_flag_off_skips_the_check(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        client._app.state.breached_password_checker = breached.StaticRangeProvider(["abc"])
        async with session_factory() as session:
            await ensure_defaults(session)
            request = SimpleNamespace(app=client._app)
            assert await breached.breached_problem(request, session, "abc") is None  # type: ignore[arg-type]


# ------------------------------------------------------------------ request id on audit rows


class TestRequestId:
    async def test_header_echoed_and_stored_on_audit_row(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.admin_activity_views"])
        headers = await auth(seeded["staff_email"])
        rid = "req-1234567890"
        r = await client.post(
            f"/api/admin/views/cameras/{seeded['source_id']}/disable",
            headers={**headers, "X-Request-ID": rid},
            json={"reason": "tamper reported"},
        )
        assert r.status_code == 200, r.text
        assert r.headers["x-request-id"] == rid
        rows = await _audit(session_factory, "camera.admin_disabled")
        assert rows[0].request_id == rid

    async def test_hostile_request_id_is_replaced(self, client, seeded) -> None:  # noqa: ANN001
        r = await client.get("/api/health", headers={"X-Request-ID": "bad id\nwith newline"})
        assert re.fullmatch(r"[0-9a-f]{32}", r.headers["x-request-id"])


# ------------------------------------------------------------------ platform roles


class TestPlatformRoles:
    @pytest.fixture(autouse=True)
    async def _setup(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        await _make_user(session_factory, seeded["org_id"], "support@vp.test", PlatformRole.SUPPORT)
        await _make_user(session_factory, seeded["org_id"], "billing@vp.test", PlatformRole.BILLING)
        await _flags(client, session_factory, ["feature.quotas"])

    async def test_support_reads_but_cannot_write_console(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth("support@vp.test")
        assert (await client.get("/api/admin/users", headers=headers)).status_code == 200
        assert (await client.get("/api/admin/flags", headers=headers)).status_code == 200
        write = await client.post(
            f"/api/admin/users/{seeded['org_id']}/suspend", headers=headers, json={"reason": "x"}
        )
        assert write.status_code == 403
        flag = await client.post(
            "/api/admin/flags",
            headers=headers,
            json={"key": "feature.zzz", "reason": "x"},
        )
        assert flag.status_code == 403

    async def test_billing_writes_overrides_but_not_console_or_models(
        self, client, seeded, auth
    ) -> None:  # noqa: ANN001
        headers = await auth("billing@vp.test")
        url = f"/api/admin/orgs/{seeded['org_id']}/quota-overrides/frames"
        put = await client.put(url, headers=headers, json={"limitValue": 5, "reason": "goodwill"})
        assert put.status_code == 200, put.text
        assert (await client.get("/api/admin/users", headers=headers)).status_code == 200
        assert (
            await client.post(
                "/api/admin/flags", headers=headers, json={"key": "feature.zzz", "reason": "x"}
            )
        ).status_code == 403
        assert (await client.get("/api/admin/model-bindings", headers=headers)).status_code == 403

    async def test_support_cannot_write_billing(self, client, seeded, auth) -> None:  # noqa: ANN001
        headers = await auth("support@vp.test")
        url = f"/api/admin/orgs/{seeded['org_id']}/quota-overrides/frames"
        assert (
            await client.put(url, headers=headers, json={"limitValue": 5, "reason": "x"})
        ).status_code == 403
        assert (
            await client.get(f"/api/admin/orgs/{seeded['org_id']}/quota-overrides", headers=headers)
        ).status_code == 200

    async def test_tenant_roles_have_no_platform_access(self, client, seeded, auth) -> None:  # noqa: ANN001
        for email in (seeded["owner_email"], seeded["member_email"]):
            headers = await auth(email)
            assert (await client.get("/api/admin/users", headers=headers)).status_code == 403
            url = f"/api/admin/orgs/{seeded['org_id']}/quota-overrides"
            assert (await client.get(url, headers=headers)).status_code == 403

    async def test_grant_and_revoke_role_is_admin_only_and_audited(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        member_id = await _user_id(session_factory, seeded["member_email"])
        url = f"/api/admin/users/{member_id}/platform-role"
        body = {"platformRole": "SUPPORT", "reason": "joins support rota"}
        support = await auth("support@vp.test")
        assert (await client.put(url, headers=support, json=body)).status_code == 403
        owner = await auth(seeded["owner_email"])
        assert (await client.put(url, headers=owner, json=body)).status_code == 403
        staff = await auth(seeded["staff_email"])
        ok = await client.put(url, headers=staff, json=body)
        assert ok.status_code == 200 and ok.json()["platformRole"] == "SUPPORT"
        rows = await _audit(session_factory, "user.platform_role_changed")
        assert rows[0].metadata_json["new"] == {"platformRole": "SUPPORT"}
        staff_id = await _user_id(session_factory, seeded["staff_email"])
        own = await client.put(
            f"/api/admin/users/{staff_id}/platform-role",
            headers=staff,
            json={"platformRole": "NONE", "reason": "oops"},
        )
        assert own.status_code == 400

    async def test_staff_roles_count_as_admin_for_two_factor(self) -> None:
        from visionpilot_core.enums import UserRole

        from app.services.accounts import is_admin_role

        assert is_admin_role(UserRole.MEMBER, PlatformRole.SUPPORT)
        assert is_admin_role(UserRole.MEMBER, PlatformRole.BILLING)
        assert not is_admin_role(UserRole.MEMBER, PlatformRole.NONE)


# ------------------------------------------------------------------ impersonation

#: GET routes a support session may read. Each was checked to return no secrets, exports or
#: key material (the device key route returns key ids only).
REVIEWED_READABLE = frozenset(
    {
        "/api/detectors",
        "/api/detectors/presets",
        "/api/detectors/{detector_id}",
        "/api/detectors/{detector_id}/examples",
        "/api/eval/runs",
        "/api/eval/runs/{run_id}",
        "/api/eval/sets",
        "/api/eval/sets/{set_id}",
        "/api/eval/sets/{set_id}/items",
        "/api/incidents",
        "/api/incidents/{incident_id}",
        "/api/incidents/{incident_id}/timeline",
        "/api/nl/drafts",
        "/api/nl/drafts/{draft_id}",
        "/api/search/events",
        "/api/search/index",
        "/api/sources/{source_id}/examples",
        "/api/sources/{source_id}/threshold",
        "/api/sources/{source_id}/threshold/history",
        "/api/arming",
        "/api/arming/schedules",
        "/api/auth/me",
        "/api/auth/security-history",
        "/api/camera-alerts",
        "/api/catalog",
        "/api/catalog/actions",
        "/api/catalog/presets",
        "/api/connectors",
        "/api/connectors/{connector_id}/discovery",
        "/api/connectors/{connector_id}/discovery/{discovery_id}",
        "/api/connectors/{connector_id}/discovery/{discovery_id}/cameras",
        "/api/deliveries",
        "/api/deliveries/awaiting-confirmation",
        "/api/devices",
        "/api/devices/{device_id}",
        "/api/devices/{device_id}/commands",
        "/api/devices/{device_id}/keys",
        "/api/devices/{device_id}/ota",
        "/api/devices/{device_id}/states",
        "/api/events",
        "/api/events/stats",
        "/api/events/{event_id}",
        "/api/flags",
        "/api/flags/evaluate",
        "/api/health",
        "/api/health/ready",
        "/api/invites",
        "/api/notifications/held",
        "/api/notifications/prefs",
        "/api/oncall/pages",
        "/api/oncall/people",
        "/api/oncall/schedules",
        "/api/oncall/schedules/{schedule_id}/current",
        "/api/oncall/schedules/{schedule_id}/shifts",
        "/api/rules",
        "/api/rules/firings",
        "/api/rules/{rule_id}",
        "/api/sensors",
        "/api/sensors/{sensor_id}",
        "/api/sensors/{sensor_id}/history",
        "/api/sources",
        "/api/sources/onvif/discover",
        "/api/sources/{source_id}",
        "/api/sources/{source_id}/masks",
        "/api/sources/{source_id}/masks/connector-format",
        "/api/triggers",
        "/api/triggers/{trigger_id}",
        "/api/usage/history",
        "/api/usage/summary",
        "/api/voice/consents",
        # FastAPI's own documentation routes.
        "/api/docs",
        "/api/openapi.json",
        "/docs/oauth2-redirect",
        "/redoc",
    }
)


class TestImpersonation:
    @pytest.fixture(autouse=True)
    async def _setup(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.impersonation"])
        self.mailbox = FakeEmailSender()
        client._app.state.email_sender = self.mailbox
        self.secret = await _enrol(session_factory, seeded["staff_email"])

    async def _code(self, session_factory) -> str:  # noqa: ANN001
        # Clear the replay guard so the same time step can be used for login and for start.
        async with session_factory() as session:
            await session.execute(sa.update(User).values(totp_last_step=None))
            await session.commit()
        return totp.code_at(self.secret)

    async def _start(self, client, seeded, session_factory, **over):  # noqa: ANN001, ANN202
        staff = await client.post(
            "/api/auth/login",
            json={
                "email": seeded["staff_email"],
                "password": seeded["password"],
                "totpCode": await self._code(session_factory),
            },
        )
        assert staff.status_code == 200, staff.text
        headers = {"Authorization": f"Bearer {staff.json()['accessToken']}"}
        subject_id = await _user_id(session_factory, seeded["member_email"])
        body = {
            "subjectUserId": subject_id,
            "reason": "customer cannot see events",
            "ticket": "SUP-123",
            "totpCode": await self._code(session_factory),
        } | over
        return headers, await client.post("/api/admin/impersonation", headers=headers, json=body)

    async def test_flag_off_hides_routes(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.impersonation"], on=False)
        headers = await auth(seeded["staff_email"])
        r = await client.post("/api/admin/impersonation", headers=headers, json={})
        assert r.status_code == 404

    async def test_turning_the_flag_off_ends_live_sessions(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        _, r = await self._start(client, seeded, session_factory)
        assert r.status_code == 201, r.text
        imp = {"Authorization": f"Bearer {r.json()['accessToken']}"}
        assert (await client.get("/api/sources", headers=imp)).status_code == 200
        await _flags(client, session_factory, ["feature.impersonation"], on=False)
        assert (await client.get("/api/sources", headers=imp)).status_code == 401

    def test_every_get_route_outside_the_blocklist_is_reviewed(self, client) -> None:  # noqa: ANN001
        """New read routes must be reviewed before support sessions can reach them.

        The blocklist is allow-by-default, so this test is the allowlist: a route that returns
        secrets or exports must go into ``IMPERSONATION_BLOCKED_PREFIXES``. One that is safe for
        support to read is added to ``REVIEWED_READABLE`` below. Anything else fails here.
        """
        from app.deps import IMPERSONATION_BLOCKED_PREFIXES

        paths = client._app.openapi()["paths"]
        reachable = {
            path
            for path, ops in paths.items()
            if "get" in ops and not path.startswith(IMPERSONATION_BLOCKED_PREFIXES)
        }
        unreviewed = reachable - REVIEWED_READABLE
        assert not unreviewed, f"Review for impersonation (block or allow): {sorted(unreviewed)}"

    async def test_only_platform_admin_with_second_factor(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _make_user(session_factory, seeded["org_id"], "support@vp.test", PlatformRole.SUPPORT)
        member_id = await _user_id(session_factory, seeded["member_email"])
        body = {"subjectUserId": member_id, "reason": "long enough reason", "ticket": "T-1"}
        for email in (seeded["owner_email"], seeded["member_email"], "support@vp.test"):
            headers = await auth(email)
            r = await client.post(
                "/api/admin/impersonation", headers=headers, json=body | {"totpCode": "123456"}
            )
            assert r.status_code == 403, email
        # Admin but wrong code.
        headers, r = await self._start(client, seeded, session_factory, totpCode="000000")
        assert r.status_code == 403
        assert len(await _audit(session_factory, "impersonation.denied")) == 1
        # Admin and no code at all.
        headers, r = await self._start(client, seeded, session_factory, totpCode=None)
        assert r.status_code == 403

    async def test_requires_enrolled_admin(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        async with session_factory() as session:
            await session.execute(sa.update(User).values(totp_enabled_at=None))
            await session.commit()
        headers = await auth(seeded["staff_email"])
        member_id = await _user_id(session_factory, seeded["member_email"])
        r = await client.post(
            "/api/admin/impersonation",
            headers=headers,
            json={
                "subjectUserId": member_id,
                "reason": "long enough reason",
                "ticket": "T-1",
                "totpCode": "123456",
            },
        )
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "two_factor_required"

    async def test_cannot_impersonate_staff_self_or_suspended(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        staff_id = await _user_id(session_factory, seeded["staff_email"])
        _, r = await self._start(client, seeded, session_factory, subjectUserId=staff_id)
        assert r.status_code == 400
        member_id = await _user_id(session_factory, seeded["member_email"])
        async with session_factory() as session:
            await session.execute(
                sa.update(User).where(User.id == member_id).values(is_suspended=True)
            )
            await session.commit()
        _, r = await self._start(client, seeded, session_factory)
        assert r.status_code == 400

    async def test_session_is_read_only_audited_banner_and_notified(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        _, r = await self._start(client, seeded, session_factory)
        assert r.status_code == 201, r.text
        data = r.json()
        assert "refreshToken" not in data
        imp = {"Authorization": f"Bearer {data['accessToken']}"}

        # Time-boxed to 15 minutes.
        expires = datetime.fromisoformat(data["expiresAt"].replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=UTC)
        assert (
            timedelta(minutes=14) < expires - datetime.now(UTC) <= timedelta(minutes=15, seconds=5)
        )

        me = await client.get("/api/auth/me", headers=imp)
        assert me.status_code == 200
        assert me.json()["email"] == seeded["member_email"]
        banner = me.json()["impersonation"]
        assert banner["sessionId"] == data["sessionId"]
        staff_id = await _user_id(session_factory, seeded["staff_email"])
        assert banner["actorId"] == staff_id

        # Reads work, writes and secrets do not.
        assert (await client.get("/api/sources", headers=imp)).status_code == 200
        assert (
            await client.post("/api/sources", headers=imp, json={"name": "x"})
        ).status_code == 403
        assert (
            await client.post("/api/auth/2fa/disable", headers=imp, json={"password": "x"})
        ).status_code == 403
        assert (await client.post("/api/auth/ws-ticket", headers=imp)).status_code == 403
        for path in ("/api/api-keys", "/api/billing/state", "/api/admin/users"):
            assert (await client.get(path, headers=imp)).status_code == 403, path

        # Every request is audited with actor and subject, including the refused ones.
        rows = await _audit(session_factory, "impersonation.request")
        assert len(rows) >= 7
        assert all(r.actor_id == staff_id for r in rows)
        assert all(r.metadata_json["subjectId"] == r.target_id for r in rows)
        assert all(r.request_id for r in rows)
        assert any(r.metadata_json["blocked"] for r in rows)
        started = await _audit(session_factory, "impersonation.started")
        assert started[0].metadata_json["ticket"] == "SUP-123"
        assert started[0].metadata_json["reason"] == "customer cannot see events"

        # The user is told and sees it in their security history.
        assert any(m.to == seeded["member_email"] for m in self.mailbox.sent)
        member = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        history = await client.get(
            "/api/auth/security-history",
            headers={"Authorization": f"Bearer {member.json()['accessToken']}"},
        )
        assert [i["action"] for i in history.json()["items"]] == ["impersonation.started"]
        assert history.json()["items"][0]["ticket"] == "SUP-123"
        assert history.json()["nextCursor"] is None

    async def test_cannot_step_up_into_staff_or_start_another(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        _, r = await self._start(client, seeded, session_factory)
        imp = {"Authorization": f"Bearer {r.json()['accessToken']}"}
        again = await client.post(
            "/api/admin/impersonation",
            headers=imp,
            json={
                "subjectUserId": "x",
                "reason": "long enough reason",
                "ticket": "T",
                "totpCode": "123456",
            },
        )
        assert again.status_code == 403

    async def test_expiry_and_end_stop_the_token_immediately(
        self, client, seeded, session_factory
    ) -> None:  # noqa: ANN001
        _, r = await self._start(client, seeded, session_factory)
        imp = {"Authorization": f"Bearer {r.json()['accessToken']}"}
        sid = r.json()["sessionId"]
        async with session_factory() as session:
            row = await session.get(ImpersonationSession, sid)
            assert row is not None
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await session.commit()
        assert (await client.get("/api/auth/me", headers=imp)).status_code == 401

        _, r2 = await self._start(client, seeded, session_factory)
        imp2 = {"Authorization": f"Bearer {r2.json()['accessToken']}"}
        assert (await client.get("/api/auth/me", headers=imp2)).status_code == 200
        assert (await client.post("/api/auth/impersonation/end", headers=imp2)).status_code == 200
        assert (await client.get("/api/auth/me", headers=imp2)).status_code == 401
        assert len(await _audit(session_factory, "impersonation.ended")) == 1

    async def test_actor_demotion_ends_session(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        _, r = await self._start(client, seeded, session_factory)
        imp = {"Authorization": f"Bearer {r.json()['accessToken']}"}
        async with session_factory() as session:
            await session.execute(
                sa.update(User)
                .where(User.email == seeded["staff_email"])
                .values(platform_role=PlatformRole.NONE)
            )
            await session.commit()
        assert (await client.get("/api/auth/me", headers=imp)).status_code == 401

    async def test_ttl_is_capped(self) -> None:
        from pydantic import ValidationError

        from app.config import Settings

        with pytest.raises(ValidationError):
            Settings(IMPERSONATION_TTL_SECONDS=3600)  # type: ignore[call-arg]

    async def test_admin_list_is_staff_only_and_paginated(
        self, client, seeded, session_factory, auth
    ) -> None:  # noqa: ANN001
        headers, _ = await self._start(client, seeded, session_factory)
        await self._start(client, seeded, session_factory)
        page = await client.get("/api/admin/impersonation?limit=1", headers=headers)
        assert page.status_code == 200
        assert len(page.json()["items"]) == 1 and page.json()["nextCursor"]
        nxt = await client.get(
            f"/api/admin/impersonation?limit=1&cursor={page.json()['nextCursor']}", headers=headers
        )
        assert len(nxt.json()["items"]) == 1
        owner = await auth(seeded["owner_email"])
        assert (await client.get("/api/admin/impersonation", headers=owner)).status_code == 403

    async def test_security_history_is_tenant_scoped(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        await self._start(client, seeded, session_factory)
        other = await client.post(
            "/api/auth/login",
            json={"email": seeded["intruder_email"], "password": seeded["password"]},
        )
        history = await client.get(
            "/api/auth/security-history",
            headers={"Authorization": f"Bearer {other.json()['accessToken']}"},
        )
        assert history.json()["items"] == []


# ------------------------------------------------------------------ admin views and export


class TestAdminViews:
    @pytest.fixture(autouse=True)
    async def _setup(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.admin_activity_views"])
        async with session_factory() as session:
            session.add(
                CameraSource(
                    org_id=seeded["other_org_id"],
                    name="=HYPERLINK(evil)",
                    kind=SourceKind.RTSP_DIRECT,
                    status=SourceStatus.ONLINE,
                    encrypted_url="x",
                    redacted_url="rtsp://h/s",
                )
            )
            session.add(
                ApiKey(org_id=seeded["org_id"], name="ci", key_hash="h" * 64, key_prefix="ab")
            )
            await session.commit()

    async def test_flag_off_and_authorisation(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        for email in (seeded["owner_email"], seeded["member_email"]):
            headers = await auth(email)
            assert (
                await client.get("/api/admin/views/cameras", headers=headers)
            ).status_code == 403
        assert (await client.get("/api/admin/views/cameras", headers=staff)).status_code == 200
        assert (await client.get("/api/admin/views/nope", headers=staff)).status_code == 404
        await _flags(client, session_factory, ["feature.admin_activity_views"], on=False)
        assert (await client.get("/api/admin/views/cameras", headers=staff)).status_code == 404

    async def test_filters_search_status_and_pagination(self, client, seeded, auth) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        scoped = await client.get(
            f"/api/admin/views/cameras?orgId={seeded['other_org_id']}", headers=staff
        )
        assert [i["orgId"] for i in scoped.json()["items"]] == [seeded["other_org_id"]]
        assert "redactedUrl" in scoped.json()["items"][0]["detail"]
        assert "encryptedUrl" not in scoped.text and "secret" not in scoped.text
        online = await client.get("/api/admin/views/cameras?status=online", headers=staff)
        assert len(online.json()["items"]) == 1
        found = await client.get("/api/admin/views/cameras?q=front", headers=staff)
        assert [i["name"] for i in found.json()["items"]] == ["Front Gate"]
        page = await client.get("/api/admin/views/cameras?limit=1", headers=staff)
        assert page.json()["nextCursor"]
        nxt = await client.get(
            f"/api/admin/views/cameras?limit=1&cursor={page.json()['nextCursor']}", headers=staff
        )
        assert len(nxt.json()["items"]) == 1
        assert nxt.json()["items"][0]["id"] != page.json()["items"][0]["id"]

    async def test_users_view_hides_secrets_and_sessions_view_lists_metadata(
        self, client, seeded, auth
    ) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        users = await client.get("/api/admin/views/users", headers=staff)
        assert "passwordHash" not in users.text and "totpSecret" not in users.text
        sessions = await client.get("/api/admin/views/sessions?active=true", headers=staff)
        assert sessions.status_code == 200
        assert "tokenHash" not in sessions.text

    async def test_actions_need_platform_admin_reason_and_are_audited(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _make_user(session_factory, seeded["org_id"], "support@vp.test", PlatformRole.SUPPORT)
        support = await auth("support@vp.test")
        staff = await auth(seeded["staff_email"])
        url = f"/api/admin/views/cameras/{seeded['source_id']}/disable"
        assert (
            await client.post(url, headers=support, json={"reason": "tamper"})
        ).status_code == 403
        owner = await auth(seeded["owner_email"])
        assert (await client.post(url, headers=owner, json={"reason": "tamper"})).status_code == 403
        assert (await client.post(url, headers=staff, json={})).status_code == 422
        assert (await client.post(url, headers=staff, json={"reason": "tamper"})).status_code == 200
        async with session_factory() as session:
            cam = await session.get(CameraSource, seeded["source_id"])
        assert cam is not None and cam.status is SourceStatus.DISABLED
        row = (await _audit(session_factory, "camera.admin_disabled"))[0]
        assert row.org_id == seeded["org_id"]
        assert row.metadata_json["reason"] == "tamper"
        assert row.metadata_json["new"] == {"status": "DISABLED"}

    async def test_api_key_revoke_and_2fa_reset_and_session_revoke(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        async with session_factory() as session:
            key_id = (await session.execute(sa.select(ApiKey.id))).scalar_one()
        r = await client.post(
            f"/api/admin/views/api-keys/{key_id}/revoke", headers=staff, json={"reason": "leaked"}
        )
        assert r.status_code == 200
        async with session_factory() as session:
            assert (await session.get(ApiKey, key_id)).revoked_at is not None  # type: ignore[union-attr]

        member_id = await _user_id(session_factory, seeded["member_email"])
        await _enrol(session_factory, seeded["member_email"])
        member = await auth(seeded["member_email"]) if False else None
        assert member is None
        reset = await client.post(
            f"/api/admin/views/users/{member_id}/reset-2fa", headers=staff, json={"reason": "lost"}
        )
        assert reset.status_code == 200
        async with session_factory() as session:
            user = await session.get(User, member_id)
        assert user is not None and user.totp_enabled_at is None
        staff_id = await _user_id(session_factory, seeded["staff_email"])
        own = await client.post(
            f"/api/admin/views/users/{staff_id}/reset-2fa", headers=staff, json={"reason": "lost"}
        )
        assert own.status_code == 400

        login = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        refresh = login.json()["refreshToken"]
        rev = await client.post(
            f"/api/admin/views/users/{member_id}/revoke-sessions",
            headers=staff,
            json={"reason": "compromised"},
        )
        assert rev.status_code == 200
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": refresh})
        ).status_code == 401

    async def test_unknown_ids_are_404(self, client, seeded, auth) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        for path in (
            "cameras/none/disable",
            "triggers/none/disable",
            "devices/none/revoke",
            "api-keys/none/revoke",
            "webhooks/none/disable",
            "users/none/revoke-sessions",
        ):
            r = await client.post(f"/api/admin/views/{path}", headers=staff, json={"reason": "abc"})
            assert r.status_code == 404, path


class TestCsvExport:
    @pytest.fixture(autouse=True)
    async def _setup(self, client, seeded, session_factory) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.admin_activity_views"])
        async with session_factory() as session:
            session.add(
                CameraSource(
                    org_id=seeded["other_org_id"],
                    name="=HYPERLINK(evil)",
                    kind=SourceKind.RTSP_DIRECT,
                    status=SourceStatus.ONLINE,
                    encrypted_url="x",
                    redacted_url="rtsp://h/s",
                )
            )
            await session.commit()

    async def test_flag_gates_export(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        staff = await auth(seeded["staff_email"])
        assert (
            await client.get("/api/admin/views/cameras/export.csv", headers=staff)
        ).status_code == 404
        await _flags(client, session_factory, ["feature.admin_csv_export"])
        r = await client.get("/api/admin/views/cameras/export.csv", headers=staff)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/csv")

    async def test_export_is_audited_and_neutralises_formulas(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.admin_csv_export"])
        staff = await auth(seeded["staff_email"])
        r = await client.get(
            f"/api/admin/views/cameras/export.csv?orgId={seeded['other_org_id']}", headers=staff
        )
        lines = r.text.strip().split("\n")
        assert lines[0].startswith("id,orgId,name,status")
        assert len(lines) == 2
        assert "'=HYPERLINK(evil)" in lines[1]
        assert ",=HYPERLINK" not in lines[1]
        assert "secret" not in r.text
        row = (await _audit(session_factory, "admin.export"))[0]
        assert row.metadata_json["view"] == "cameras"
        assert row.metadata_json["rows"] == 1
        assert row.metadata_json["filters"]["orgId"] == seeded["other_org_id"]
        assert row.actor_id == await _user_id(session_factory, seeded["staff_email"])
        assert row.request_id

    async def test_support_may_export_tenants_may_not(
        self, client, seeded, auth, session_factory
    ) -> None:  # noqa: ANN001
        await _flags(client, session_factory, ["feature.admin_csv_export"])
        await _make_user(session_factory, seeded["org_id"], "support@vp.test", PlatformRole.SUPPORT)
        assert (
            await client.get(
                "/api/admin/views/cameras/export.csv", headers=await auth("support@vp.test")
            )
        ).status_code == 200
        for email in (seeded["owner_email"], seeded["member_email"]):
            r = await client.get("/api/admin/views/cameras/export.csv", headers=await auth(email))
            assert r.status_code == 403
        assert len(await _audit(session_factory, "admin.export")) == 1

    def test_csv_cell_defuses_formulas(self) -> None:
        from app.routers.admin_views import csv_cell

        for lead in ("=1+1", "+1", "-1", "@SUM(A1)", "\tcmd"):
            assert csv_cell(lead).startswith("'")
        assert csv_cell("plain") == "plain"
        assert csv_cell(None) == ""


# ------------------------------------------------------------------ realtime adapter


class TestRealtimeAdapter:
    def test_disabled_by_default(self) -> None:
        from app.config import get_settings

        assert build_client_manager(get_settings()) is None

    def test_enabled_builds_manager_from_redis_url(self) -> None:
        seen: list[str] = []

        def fake(url: str) -> object:
            seen.append(url)
            return "manager"

        settings = SimpleNamespace(REALTIME_REDIS_ADAPTER=True, REDIS_URL="redis://r:6379")
        assert build_client_manager(settings, factory=fake) == "manager"  # type: ignore[arg-type]
        assert seen == ["redis://r:6379"]

    def test_manager_is_handed_to_socketio(self) -> None:
        from app.realtime import Realtime

        class FakeManager:
            name = "asgi"

            def __init__(self) -> None:
                self.server = None

            def set_server(self, server):  # noqa: ANN001, ANN201
                self.server = server

            def initialize(self) -> None:
                return None

        manager = FakeManager()
        rt = Realtime([], client_manager=manager)
        assert rt.server.manager is manager


# ------------------------------------------------------------------ re-encryption job


class TestReencryptJob:
    @pytest.fixture(autouse=True)
    def _keyring(self):  # noqa: ANN202
        yield
        crypto.configure_keyring(crypto.DEFAULT_KEY_ID, {})

    async def test_report_then_apply_moves_everything_to_the_active_key(
        self, session_factory, seeded
    ) -> None:  # noqa: ANN001
        from app import reencrypt

        old_hex = "11" * 32
        active_hex = "22" * 32
        crypto.configure_keyring("old", {})
        retired_payload = encrypt_secret("rtsp://old-host/1", old_hex)
        crypto.configure_keyring("new", {"old": old_hex})

        async with session_factory() as session:
            cams = (await session.execute(sa.select(CameraSource))).scalars().all()
            assert len(cams) >= 1
            cams[0].encrypted_url = retired_payload
            await session.commit()
            first_id = cams[0].id

        async with session_factory() as session:
            report = await reencrypt.run(session, apply=False, key_hex=active_hex)
        cam_report = next(
            r for r in report if r.table == "camera_sources" and r.column == "encrypted_url"
        )
        assert cam_report.remaining["old"] == 1 and cam_report.rewritten == 0
        assert "Do not remove a retired key" in reencrypt.format_report(report, apply=False)

        async with session_factory() as session:
            report = await reencrypt.run(session, apply=True, key_hex=active_hex)
        assert not any(r.remaining for r in report)
        async with session_factory() as session:
            cam = await session.get(CameraSource, first_id)
            assert cam is not None
            assert crypto.key_id_of(cam.encrypted_url) == "new"
            assert decrypt_secret(cam.encrypted_url, active_hex) == "rtsp://old-host/1"
        assert "Retired keys can be removed" in reencrypt.format_report(report, apply=True)

    async def test_unreadable_rows_are_counted_and_left_alone(
        self, session_factory, seeded
    ) -> None:  # noqa: ANN001
        from app import reencrypt

        active_hex = "22" * 32
        crypto.configure_keyring("new", {})
        stranded = "gone~" + "00" * 12 + ":" + "00" * 32
        async with session_factory() as session:
            cam = (await session.execute(sa.select(CameraSource))).scalars().first()
            assert cam is not None
            cam.encrypted_url = stranded
            await session.commit()
            cam_id = cam.id
        async with session_factory() as session:
            report = await reencrypt.run(session, apply=True, key_hex=active_hex)
        row = next(r for r in report if r.table == "camera_sources" and r.column == "encrypted_url")
        assert row.failed == 1 and row.remaining["gone"] == 1
        async with session_factory() as session:
            cam = await session.get(CameraSource, cam_id)
            assert cam is not None and cam.encrypted_url == stranded

    def test_every_encrypted_column_is_discovered(self) -> None:
        from app import reencrypt

        found = {(m.__tablename__, a) for m, a in reencrypt.encrypted_columns()}  # type: ignore[attr-defined]
        assert ("camera_sources", "encrypted_url") in found
        assert ("users", "totp_secret_encrypted") in found
        assert ("devices", "signing_key_encrypted") in found


class TestBreachedListLoading:
    async def test_file_is_indexed_off_the_event_loop_and_only_once(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ) -> None:  # noqa: ANN001
        import asyncio
        import threading

        path = tmp_path / "hibp.txt"
        digest = breached.sha1_hex("hunter2hunter2")
        path.write_text(f"{digest}:42\n", encoding="ascii")
        provider = breached.FileRangeProvider(str(path))
        threads: list[int] = []
        original = provider._load

        def spy():  # noqa: ANN202
            threads.append(threading.get_ident())
            return original()

        monkeypatch.setattr(provider, "_load", spy)
        results = await asyncio.gather(
            *(breached.is_breached(provider, "hunter2hunter2") for _ in range(5))
        )
        assert all(results)
        assert len(threads) == 1
        assert threads[0] != threading.get_ident()
