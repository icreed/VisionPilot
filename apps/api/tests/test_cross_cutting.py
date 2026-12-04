"""Cross-cutting platform behaviour: pagination, feature flags, admin console, hardening."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from fastapi import Depends
from httpx import AsyncClient, Response

from app.clientip import parse_networks, resolve_client_ip
from app.deps import require_flag
from app.models import AuditLog, User
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.services.flags import bucket
from app.services.netguard import UnsafeUrl, is_blocked_ip, resolve_public_url
from app.services.ratelimit import RateLimiter, RedisBackend

# ------------------------------------------------------------------ helpers


async def _admin(auth, seeded) -> dict[str, str]:  # noqa: ANN001
    return await auth(seeded["staff_email"])


async def _ids(session_factory, email: str) -> str:  # noqa: ANN001
    async with session_factory() as session:
        return (await session.execute(sa.select(User.id).where(User.email == email))).scalar_one()


# ------------------------------------------------------------------ pagination


class TestPagination:
    async def test_walks_all_pages_without_duplicates_or_gaps(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        base = datetime(2026, 1, 1, tzinfo=UTC)
        async with session_factory() as session:
            # Many rows share a timestamp, so the id tie-break is what keeps pages stable.
            session.add_all(
                User(
                    org_id=seeded["org_id"],
                    email=f"bulk{i:04d}@load.test",
                    password_hash="x",
                    created_at=base + timedelta(seconds=i // 7),
                )
                for i in range(230)
            )
            await session.commit()
        headers = await _admin(auth, seeded)

        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            params = {"limit": 50, **({"cursor": cursor} if cursor else {})}
            response = await client.get("/api/admin/users", params=params, headers=headers)
            assert response.status_code == 200, response.text
            body = response.json()
            seen.extend(item["id"] for item in body["items"])
            pages += 1
            cursor = body["nextCursor"]
            if cursor is None:
                break

        assert len(seen) == len(set(seen)) == 230 + 4  # bulk rows plus the seeded users
        assert pages == 5

    async def test_new_rows_do_not_shift_later_pages(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        headers = await _admin(auth, seeded)
        first = (await client.get("/api/admin/users?limit=2", headers=headers)).json()
        async with session_factory() as session:
            session.add(User(org_id=seeded["org_id"], email="late@load.test", password_hash="x"))
            await session.commit()
        second = (
            await client.get(
                f"/api/admin/users?limit=2&cursor={first['nextCursor']}", headers=headers
            )
        ).json()
        first_ids = {i["id"] for i in first["items"]}
        assert first_ids.isdisjoint(i["id"] for i in second["items"])

    async def test_limit_is_clamped_not_rejected(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        async with session_factory() as session:
            session.add_all(
                User(org_id=seeded["org_id"], email=f"c{i}@load.test", password_hash="x")
                for i in range(210)
            )
            await session.commit()
        headers = await _admin(auth, seeded)
        body = (await client.get("/api/admin/users?limit=100000", headers=headers)).json()
        assert len(body["items"]) == 200
        assert body["nextCursor"]
        assert clamp_limit(None) == 50
        assert clamp_limit(0) == 1
        assert clamp_limit(-5) == 1

    async def test_bad_tampered_and_foreign_cursors_are_400(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        headers = await _admin(auth, seeded)
        for bad in ("garbage", "a.b", encode_cursor("x", "usr_1", "")[:-2] + "zz"):
            response = await client.get("/api/admin/users", params={"cursor": bad}, headers=headers)
            assert response.status_code == 400, bad

        page = (await client.get("/api/admin/users?limit=1", headers=headers)).json()
        # A valid cursor replayed against a different filter is rejected.
        replay = await client.get(
            "/api/admin/users",
            params={"cursor": page["nextCursor"], "q": "demo"},
            headers=headers,
        )
        assert replay.status_code == 400

    def test_cursor_round_trip(self) -> None:
        now = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)
        value, row_id = decode_cursor(encode_cursor(now, "evt_1", "abc"), "abc")
        assert value == now and row_id == "evt_1"
        with pytest.raises(Exception):  # noqa: B017, PT011
            decode_cursor(encode_cursor(now, "evt_1", "abc"), "other")

    async def test_sources_triggers_deliveries_return_items_and_next_cursor(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        for path in ("/api/sources", "/api/triggers", "/api/deliveries"):
            response = await client.get(f"{path}?limit=1", headers=headers)
            assert response.status_code == 200
            body = response.json()
            assert set(body) == {"items", "nextCursor"}
            assert isinstance(body["items"], list)
            assert "x-next-cursor" not in response.headers
        for i in range(2):
            created = await client.post(
                "/api/sources",
                headers=headers,
                json={"name": f"extra{i}", "streamUrl": "rtsp://8.8.8.8/stream"},
            )
            assert created.status_code == 201, created.text
        first = (await client.get("/api/sources?limit=1", headers=headers)).json()
        assert len(first["items"]) == 1 and first["nextCursor"]
        second = (
            await client.get(f"/api/sources?limit=1&cursor={first['nextCursor']}", headers=headers)
        ).json()
        assert second["items"][0]["id"] != first["items"][0]["id"]
        assert (await client.get("/api/events?limit=10", headers=headers)).json()[
            "nextCursor"
        ] is None
        assert (await client.get("/api/events?cursor=bogus", headers=headers)).status_code == 400


# ------------------------------------------------------------------ feature flags


async def _set_flag(client, headers, key, **body) -> Response:  # noqa: ANN001
    return await client.patch(
        f"/api/admin/flags/{key}", json={"reason": "test", **body}, headers=headers
    )


class TestFlags:
    async def test_evaluate_defaults_for_current_user(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        flags = (await client.get("/api/flags/evaluate", headers=headers)).json()["flags"]
        assert flags["ui.dashboard.stats"] is True
        assert flags["feature.devices"] is False
        assert (await client.get("/api/flags", headers=headers)).json()["flags"] == flags
        # Only key to boolean pairs, never rule detail.
        assert all(isinstance(v, bool) for v in flags.values())

    async def test_admin_only(self, client: AsyncClient, auth, seeded) -> None:  # noqa: ANN001
        member = await auth(seeded["member_email"])
        owner = await auth(seeded["owner_email"])
        for headers in (member, owner):
            assert (await client.get("/api/admin/flags", headers=headers)).status_code == 403
            assert (
                await client.patch(
                    "/api/admin/flags/feature.devices", json={"reason": "x"}, headers=headers
                )
            ).status_code == 403
        assert (await client.get("/api/flags")).status_code == 401

    async def test_toggle_global_is_reflected_and_audited(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        member = await auth(seeded["member_email"])
        listing = (await client.get("/api/admin/flags?limit=200", headers=admin)).json()
        assert any(f["key"] == "feature.devices" for f in listing["items"])

        response = await _set_flag(client, admin, "feature.devices", enabled=True)
        assert response.status_code == 200, response.text
        flags = (await client.get("/api/flags", headers=member)).json()["flags"]
        assert flags["feature.devices"] is True

        async with session_factory() as session:
            row = (
                await session.execute(sa.select(AuditLog).where(AuditLog.action == "flag.updated"))
            ).scalar_one()
        assert row.target_id == "feature.devices"
        assert row.metadata_json["old"]["enabled"] is False
        assert row.metadata_json["new"]["enabled"] is True
        assert row.metadata_json["reason"] == "test"
        assert row.actor_id

        detail = (await client.get("/api/admin/flags/feature.devices", headers=admin)).json()
        assert detail["history"][0]["action"] == "flag.updated"

    async def test_reason_is_required(self, client: AsyncClient, auth, seeded) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        response = await client.patch(
            "/api/admin/flags/feature.devices", json={"enabled": True}, headers=admin
        )
        assert response.status_code == 422

    async def test_scope_precedence_user_org_plan_global(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        member = await auth(seeded["member_email"])
        member_id = await _ids(session_factory, seeded["member_email"])
        key = "ui.dashboard.stats"  # on globally

        async def add(scope, ref, enabled):  # noqa: ANN001, ANN202
            r = await client.post(
                f"/api/admin/flags/{key}/rules",
                json={"scope": scope, "scopeRef": ref, "enabled": enabled, "reason": "t"},
                headers=admin,
            )
            assert r.status_code == 201, r.text
            return r.json()

        async def current() -> bool:
            return (await client.get("/api/flags", headers=member)).json()["flags"][key]

        await client.get("/api/admin/flags", headers=admin)  # seeds defaults
        assert await current() is True
        await add("plan", "free", False)
        assert await current() is False
        await add("org", seeded["org_id"], True)
        assert await current() is True  # org beats plan
        user_rule = await add("user", member_id, False)
        assert await current() is False  # user beats org

        preview = await client.get(
            f"/api/admin/flags/{key}/preview", params={"userId": member_id}, headers=admin
        )
        assert preview.json()["enabled"] is False

        removed = await client.delete(
            f"/api/admin/flags/{key}/rules/{user_rule['id']}",
            params={"reason": "cleanup"},
            headers=admin,
        )
        assert removed.status_code == 200
        assert await current() is True

        detail = (await client.get(f"/api/admin/flags/{key}", headers=admin)).json()
        assert len(detail["rules"]) == 2
        actions = {h["action"] for h in detail["history"]}
        assert {"flag.override_set", "flag.override_removed"} <= actions

    async def test_override_for_unknown_org_is_rejected(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        await client.get("/api/admin/flags", headers=admin)
        response = await client.post(
            "/api/admin/flags/ui.dashboard.stats/rules",
            json={"scope": "org", "scopeRef": "org_nope", "enabled": False, "reason": "t"},
            headers=admin,
        )
        assert response.status_code == 400

    async def test_rollout_is_stable_and_monotonic(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        users = [f"usr_{i}" for i in range(400)]
        at_30 = {u for u in users if bucket("feature.x", u) < 30}
        at_60 = {u for u in users if bucket("feature.x", u) < 60}
        assert at_30 <= at_60  # raising the percentage only adds users
        assert 60 < len(at_30) < 180  # roughly 30 percent

        admin = await _admin(auth, seeded)
        await client.get("/api/admin/flags", headers=admin)
        member = await auth(seeded["member_email"])
        member_id = await _ids(session_factory, seeded["member_email"])
        await _set_flag(client, admin, "ui.nav.devices", rolloutPercent=0)
        flags = (await client.get("/api/flags", headers=member)).json()["flags"]
        assert flags["ui.nav.devices"] is False
        await _set_flag(client, admin, "ui.nav.devices", rolloutPercent=100)
        flags = (await client.get("/api/flags", headers=member)).json()["flags"]
        assert flags["ui.nav.devices"] is True
        assert bucket("ui.nav.devices", member_id) == bucket("ui.nav.devices", member_id)

    async def test_kill_switch_needs_confirm_and_ignores_overrides(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        member = await auth(seeded["member_email"])
        await client.get("/api/admin/flags", headers=admin)
        key = "kill.relay_commands"

        assert (await _set_flag(client, admin, key, enabled=False)).status_code == 400
        assert (await _set_flag(client, admin, key, enabled=False, confirm=True)).status_code == 200
        # An org-level "on" override cannot beat a global kill.
        rule = await client.post(
            f"/api/admin/flags/{key}/rules",
            json={
                "scope": "org",
                "scopeRef": seeded["org_id"],
                "enabled": True,
                "reason": "t",
                "confirm": True,
            },
            headers=admin,
        )
        assert rule.status_code == 201
        assert (await client.get("/api/flags", headers=member)).json()["flags"][key] is False

    async def test_create_flag_validates_key(self, client: AsyncClient, auth, seeded) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        bad = await client.post(
            "/api/admin/flags", json={"key": "Bad Key", "reason": "t"}, headers=admin
        )
        assert bad.status_code == 400
        ok = await client.post(
            "/api/admin/flags",
            json={"key": "feature.new_thing", "enabled": True, "reason": "t"},
            headers=admin,
        )
        assert ok.status_code == 201
        dup = await client.post(
            "/api/admin/flags", json={"key": "feature.new_thing", "reason": "t"}, headers=admin
        )
        assert dup.status_code == 409

    async def test_require_flag_returns_404_when_off(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        app = client._app  # type: ignore[attr-defined]

        @app.get("/api/_gated", dependencies=[Depends(require_flag("feature.devices"))])
        async def gated() -> dict:
            return {"ok": True}

        admin = await _admin(auth, seeded)
        member = await auth(seeded["member_email"])
        assert (await client.get("/api/_gated", headers=member)).status_code == 404
        await _set_flag(client, admin, "feature.devices", enabled=True)
        assert (await client.get("/api/_gated", headers=member)).status_code == 200


# ------------------------------------------------------------------ admin: users, activity


class TestAdminConsole:
    async def test_user_search_and_wildcards_are_literal(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        hit = (await client.get("/api/admin/users?q=member@", headers=admin)).json()
        assert [u["email"] for u in hit["items"]] == [seeded["member_email"]]
        wild = (await client.get("/api/admin/users?q=%25", headers=admin)).json()
        assert wild["items"] == []

    async def test_suspend_blocks_everything_and_is_reversible(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        login = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        token = {"Authorization": f"Bearer {login.json()['accessToken']}"}
        refresh = login.json()["refreshToken"]
        member_id = await _ids(session_factory, seeded["member_email"])

        no_reason = await client.post(
            f"/api/admin/users/{member_id}/suspend", json={}, headers=admin
        )
        assert no_reason.status_code == 422

        done = await client.post(
            f"/api/admin/users/{member_id}/suspend", json={"reason": "abuse"}, headers=admin
        )
        assert done.status_code == 200 and done.json()["isSuspended"] is True

        # An unexpired access token stops working at once.
        assert (await client.get("/api/auth/me", headers=token)).status_code == 403
        # Login and refresh are refused with the generic message.
        relog = await client.post(
            "/api/auth/login",
            json={"email": seeded["member_email"], "password": seeded["password"]},
        )
        assert relog.status_code == 401
        assert (
            await client.post("/api/auth/refresh", json={"refreshToken": refresh})
        ).status_code == 401

        back = await client.post(
            f"/api/admin/users/{member_id}/reactivate", json={"reason": "resolved"}, headers=admin
        )
        assert back.status_code == 200 and back.json()["isSuspended"] is False
        assert (await client.get("/api/auth/me", headers=token)).status_code == 200

        async with session_factory() as session:
            actions = (
                (
                    await session.execute(
                        sa.select(AuditLog.action).where(AuditLog.target_id == member_id)
                    )
                )
                .scalars()
                .all()
            )
        assert "user.suspended" in actions and "user.reactivated" in actions

    async def test_cannot_suspend_self_or_staff_and_non_admin_is_refused(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        staff_id = await _ids(session_factory, seeded["staff_email"])
        response = await client.post(
            f"/api/admin/users/{staff_id}/suspend", json={"reason": "x"}, headers=admin
        )
        assert response.status_code == 400

        owner = await auth(seeded["owner_email"])
        member_id = await _ids(session_factory, seeded["member_email"])
        assert (
            await client.post(
                f"/api/admin/users/{member_id}/suspend", json={"reason": "x"}, headers=owner
            )
        ).status_code == 403
        assert (
            await client.post(
                "/api/admin/users/usr_missing/suspend", json={"reason": "x"}, headers=admin
            )
        ).status_code == 404

    async def test_activity_filters_by_feature_and_user(
        self, client: AsyncClient, auth, seeded, session_factory
    ) -> None:  # noqa: ANN001
        admin = await _admin(auth, seeded)
        await auth(seeded["member_email"])  # writes an auth.login row
        await _set_flag(client, admin, "feature.devices", enabled=True)

        auth_rows = (await client.get("/api/admin/activity?feature=auth", headers=admin)).json()[
            "items"
        ]
        assert auth_rows and all(r["feature"] == "auth" for r in auth_rows)

        flag_rows = (await client.get("/api/admin/activity?feature=flag", headers=admin)).json()[
            "items"
        ]
        assert [r["action"] for r in flag_rows] == ["flag.updated"]

        member_id = await _ids(session_factory, seeded["member_email"])
        by_user = (
            await client.get(f"/api/admin/activity?userId={member_id}", headers=admin)
        ).json()["items"]
        assert by_user and all(r["actorId"] == member_id for r in by_user)

        usage = (await client.get("/api/admin/usage?days=7", headers=admin)).json()
        features = {f["feature"]: f["count"] for f in usage["features"]}
        assert features["auth"] >= 2 and features["flag"] == 1

        member = await auth(seeded["member_email"])
        assert (await client.get("/api/admin/activity", headers=member)).status_code == 403


# ------------------------------------------------------------------ hardening


class TestHardening:
    async def test_security_headers_present(self, client: AsyncClient) -> None:
        response = await client.get("/api/health")
        h = response.headers
        assert h["x-content-type-options"] == "nosniff"
        assert "frame-ancestors 'none'" in h["content-security-policy"]
        assert h["strict-transport-security"].startswith("max-age=")
        assert h["referrer-policy"] == "no-referrer"
        assert "camera=()" in h["permissions-policy"]

    async def test_cors_refuses_foreign_origin_and_allows_configured(
        self, client: AsyncClient
    ) -> None:
        foreign = await client.options(
            "/api/auth/login",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "POST"},
        )
        assert "access-control-allow-origin" not in foreign.headers
        ok = await client.options(
            "/api/auth/login",
            headers={"Origin": "http://localhost:3000", "Access-Control-Request-Method": "POST"},
        )
        assert ok.headers["access-control-allow-origin"] == "http://localhost:3000"

    async def test_oversized_body_is_413(self, client: AsyncClient) -> None:
        response = await client.post(
            "/api/auth/login",
            content=b"x" * 1_100_000,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 413

    async def test_wildcard_cors_origin_is_refused_by_settings(self) -> None:
        from app.config import Settings

        with pytest.raises(ValueError):  # noqa: PT011
            Settings(CORS_ORIGINS=["*"])

    async def test_rate_limit_on_login_returns_429_with_retry_after(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        client._app.state.rate_limit_config.auth_limit = 3  # type: ignore[attr-defined]
        body = {"email": "nobody@nowhere.test", "password": "x"}
        codes = [(await client.post("/api/auth/login", json=body)).status_code for _ in range(5)]
        assert codes[:3] == [401, 401, 401]
        assert codes[3:] == [429, 429]
        blocked = await client.post("/api/auth/login", json=body)
        assert int(blocked.headers["retry-after"]) >= 1

    async def test_write_routes_are_limited_per_credential(
        self, client: AsyncClient, auth, seeded
    ) -> None:  # noqa: ANN001
        owner = await auth(seeded["owner_email"])
        member = await auth(seeded["member_email"])
        client._app.state.rate_limit_config.write_limit = 2  # type: ignore[attr-defined]
        codes = [
            (
                await client.post(
                    "/api/auth/logout", json={"refreshToken": "x" * 20}, headers=owner
                )
            ).status_code
            for _ in range(3)
        ]
        assert codes[-1] == 429
        # A different credential has its own bucket.
        other = await client.post(
            "/api/auth/logout", json={"refreshToken": "y" * 20}, headers=member
        )
        assert other.status_code != 429

    async def test_spoofed_forwarded_for_does_not_bypass_the_login_limit(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        client._app.state.rate_limit_config.auth_limit = 3  # type: ignore[attr-defined]
        body = {"email": "nobody@nowhere.test", "password": "x"}
        codes = [
            (
                await client.post(
                    "/api/auth/login", json=body, headers={"X-Forwarded-For": f"203.0.113.{i}"}
                )
            ).status_code
            for i in range(5)
        ]
        assert codes == [401, 401, 401, 429, 429]

    async def test_forwarded_for_is_honoured_from_a_trusted_proxy(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        config = client._app.state.rate_limit_config  # type: ignore[attr-defined]
        config.auth_limit = 2
        config.trusted_proxies = parse_networks(["127.0.0.1/32"])
        body = {"email": "nobody@nowhere.test", "password": "x"}
        codes = [
            (
                await client.post(
                    "/api/auth/login", json=body, headers={"X-Forwarded-For": f"203.0.113.{i}"}
                )
            ).status_code
            for i in range(4)
        ]
        assert codes == [401, 401, 401, 401]

    def test_client_ip_resolution(self) -> None:
        trusted = parse_networks(["10.0.0.0/8"])
        assert resolve_client_ip("198.51.100.9", "1.2.3.4", trusted) == "198.51.100.9"
        assert resolve_client_ip("10.0.0.5", "1.2.3.4", ()) == "10.0.0.5"
        assert resolve_client_ip("10.0.0.5", "1.2.3.4", trusted) == "1.2.3.4"
        # A client-supplied leading entry is ignored: the rightmost untrusted hop wins.
        assert resolve_client_ip("10.0.0.5", "9.9.9.9, 1.2.3.4, 10.0.0.7", trusted) == "1.2.3.4"
        assert resolve_client_ip("10.0.0.5", "not-an-ip", trusted) == "10.0.0.5"
        assert resolve_client_ip("10.0.0.5", None, trusted) == "10.0.0.5"

    async def test_junk_bearer_tokens_share_the_ip_bucket(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        client._app.state.rate_limit_config.write_limit = 2  # type: ignore[attr-defined]
        codes = [
            (
                await client.post(
                    "/api/auth/logout",
                    json={"refreshToken": "x" * 20},
                    headers={"Authorization": f"Bearer junk-{i}"},
                )
            ).status_code
            for i in range(3)
        ]
        assert codes[-1] == 429

    async def test_redis_backend_uses_one_atomic_script(self) -> None:
        calls: list[tuple] = []

        class FakeRedis:
            def __init__(self) -> None:
                self.hits: list[float] = []

            async def eval(self, _script, _numkeys, key, now, window, limit, _member):  # noqa: ANN001, ANN201
                calls.append((key, limit))
                self.hits = [h for h in self.hits if h > now - window]
                if len(self.hits) >= limit:
                    return [0, str(self.hits[0])]
                self.hits.append(now)
                return [1, "0"]

        backend = RedisBackend(FakeRedis())
        assert (await backend.hit("k", 2, 60)).allowed
        assert (await backend.hit("k", 2, 60)).allowed
        denied = await backend.hit("k", 2, 60)
        assert not denied.allowed and 1 <= denied.retry_after <= 61
        assert calls[0][0] == "rl:k"

    async def test_limiter_window_and_failure_policy(self) -> None:
        limiter = RateLimiter()
        assert (await limiter.check("k", 2, 60)).allowed
        assert (await limiter.check("k", 2, 60)).allowed
        denied = await limiter.check("k", 2, 60)
        assert not denied.allowed and denied.retry_after >= 1
        assert (await limiter.check("other", 2, 60)).allowed

        class Broken:
            async def hit(self, *_a) -> None:  # noqa: ANN002
                raise ConnectionError("redis down")

        broken = RateLimiter(Broken())  # type: ignore[arg-type]
        assert not (await broken.check("k", 1, 1, fail_closed=True)).allowed
        assert (await broken.check("k", 1, 1, fail_closed=False)).allowed

    async def test_failing_client_is_throttled_progressively(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        client._app.state.rate_limit_config.enabled = False  # type: ignore[attr-defined]
        for _ in range(5):
            bad = await client.post(
                "/api/auth/login",
                json={"email": seeded["owner_email"], "password": "wrong"},
            )
            assert bad.status_code == 401
        # The same client is now throttled, even with the right password.
        good = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        assert good.status_code == 429
        assert 1 <= int(good.headers["retry-after"]) <= 61
        # An unknown address is throttled identically, so the answer never confirms an account.
        for _ in range(5):
            await client.post(
                "/api/auth/login", json={"email": "ghost@nowhere.test", "password": "x"}
            )
        ghost = await client.post(
            "/api/auth/login", json={"email": "ghost@nowhere.test", "password": "x"}
        )
        assert ghost.status_code == 429

    async def test_third_party_cannot_lock_the_owner_out(self, client: AsyncClient, seeded) -> None:  # noqa: ANN001
        from app.deps import client_ip

        client._app.state.rate_limit_config.enabled = False  # type: ignore[attr-defined]
        app = client._app  # type: ignore[attr-defined]
        app.dependency_overrides[client_ip] = lambda: "198.51.100.7"
        try:
            for _ in range(12):
                await client.post(
                    "/api/auth/login",
                    json={"email": seeded["owner_email"], "password": "guess"},
                )
            blocked = await client.post(
                "/api/auth/login",
                json={"email": seeded["owner_email"], "password": "guess"},
            )
            assert blocked.status_code == 429
        finally:
            app.dependency_overrides.pop(client_ip, None)
        owner = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        assert owner.status_code == 200

    async def test_one_ip_spraying_many_accounts_is_refused(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        client._app.state.rate_limit_config.enabled = False  # type: ignore[attr-defined]
        from app.config import get_settings

        limit = get_settings().LOGIN_IP_FAIL_LIMIT
        for i in range(limit):
            await client.post(
                "/api/auth/login", json={"email": f"u{i}@nowhere.test", "password": "x"}
            )
        over = await client.post(
            "/api/auth/login",
            json={"email": seeded["owner_email"], "password": seeded["password"]},
        )
        assert over.status_code == 429

    async def test_login_fails_closed_when_the_limiter_backend_is_down(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        # Deliberate: failing open would leave credential stuffing unthrottled during an outage.
        class Broken:
            async def count(self, key: str, window: float):  # noqa: ANN202
                raise ConnectionError

            async def hit(self, key: str, limit: int, window: float):  # noqa: ANN202
                raise ConnectionError

            async def add(self, key: str, ttl: float) -> None:
                raise ConnectionError

        app = client._app  # type: ignore[attr-defined]
        original = app.state.rate_limiter.backend
        app.state.rate_limiter.backend = Broken()
        try:
            response = await client.post(
                "/api/auth/login",
                json={"email": seeded["owner_email"], "password": seeded["password"]},
            )
            assert response.status_code == 429
        finally:
            app.state.rate_limiter.backend = original

    async def test_step_up_is_required_after_distributed_failures(
        self, client: AsyncClient, seeded
    ) -> None:  # noqa: ANN001
        from app.config import get_settings
        from app.deps import client_ip

        client._app.state.rate_limit_config.enabled = False  # type: ignore[attr-defined]
        app = client._app  # type: ignore[attr-defined]

        class Verifier:
            async def verify(self, token: str, ip: str | None) -> bool:
                return token == "good"

        app.state.step_up_verifier = Verifier()
        try:
            for i in range(get_settings().LOGIN_ACCOUNT_STEPUP_THRESHOLD):
                app.dependency_overrides[client_ip] = lambda i=i: f"203.0.113.{i + 1}"
                await client.post(
                    "/api/auth/login",
                    json={"email": seeded["owner_email"], "password": "guess"},
                )
            app.dependency_overrides[client_ip] = lambda: "192.0.2.50"
            body = {"email": seeded["owner_email"], "password": seeded["password"]}
            needed = await client.post("/api/auth/login", json=body)
            assert needed.status_code == 403
            assert needed.json()["detail"]["code"] == "step_up_required"
            wrong = await client.post("/api/auth/login", json={**body, "stepUpToken": "bad"})
            assert wrong.status_code == 403
            ok = await client.post("/api/auth/login", json={**body, "stepUpToken": "good"})
            assert ok.status_code == 200
        finally:
            app.dependency_overrides.pop(client_ip, None)
            app.state.step_up_verifier = None


class TestRedaction:
    def test_secrets_are_redacted(self) -> None:
        from app.logging_filters import redact

        assert "abc123def456" not in redact("Authorization: Bearer abc123def456")
        assert "hunter2" not in redact("connect rtsp://admin:hunter2@10.0.0.1/stream")
        assert "s3cr3t" not in redact("refresh_token=s3cr3t&x=1")
        assert redact("plain message") == "plain message"


# ------------------------------------------------------------------ netguard


class TestNetguard:
    @pytest.mark.parametrize(
        "ip",
        [
            "127.0.0.1",
            "10.1.2.3",
            "172.16.0.9",
            "192.168.1.1",
            "169.254.169.254",
            "0.0.0.0",  # noqa: S104
            "224.0.0.1",
            "240.0.0.1",
            "100.64.0.1",
            "::1",
            "fe80::1",
            "fc00::1",
            "ff02::1",
            "::ffff:127.0.0.1",
            "::ffff:169.254.169.254",
            "2002:7f00:0001::",
            "64:ff9b::7f00:1",  # NAT64 to 127.0.0.1
            "64:ff9b::a9fe:a9fe",  # NAT64 to 169.254.169.254
            "64:ff9b::808:808",  # NAT64 prefix is blocked outright
            "2001:0:7f00:1::1",  # Teredo server 127.0.0.1
            "not-an-ip",
        ],
    )
    def test_blocked_addresses(self, ip: str) -> None:
        assert is_blocked_ip(ip)

    @pytest.mark.parametrize("ip", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
    def test_public_addresses_pass(self, ip: str) -> None:
        assert not is_blocked_ip(ip)

    async def test_resolve_pins_the_checked_ip(self) -> None:
        async def resolver(host: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        target = await resolve_public_url("https://hooks.example.com/x", resolver=resolver)
        assert target.ip == "93.184.216.34" and target.port == 443
        assert target.host_header == "hooks.example.com"

    @pytest.mark.parametrize(
        "url",
        [
            "http://hooks.example.com/x",
            "ftp://hooks.example.com/x",
            "file:///etc/passwd",
            "https://user:pw@hooks.example.com/x",
            "https://hooks.example.com@evil.test/x",
            "https://169.254.169.254/latest/meta-data",
            "https://[::1]/x",
            "https:///nohost",
            "https://hooks.example.com:notaport/x",
        ],
    )
    async def test_unsafe_urls_rejected(self, url: str) -> None:
        async def resolver(host: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        with pytest.raises(UnsafeUrl):
            await resolve_public_url(url, resolver=resolver)

    async def test_any_internal_answer_in_a_record_set_rejects(self) -> None:
        async def resolver(host: str, port: int) -> list[str]:
            return ["93.184.216.34", "10.0.0.5"]

        with pytest.raises(UnsafeUrl):
            await resolve_public_url("https://rebind.example.com/x", resolver=resolver)

    async def test_unresolvable_host_rejected(self) -> None:
        async def resolver(host: str, port: int) -> list[str]:
            raise OSError("nxdomain")

        with pytest.raises(UnsafeUrl):
            await resolve_public_url("https://nope.example.com/x", resolver=resolver)

    async def test_http_allowed_only_when_caller_opts_in(self) -> None:
        async def resolver(host: str, port: int) -> list[str]:
            return ["93.184.216.34"]

        target = await resolve_public_url(
            "http://hooks.example.com:8080/x",
            schemes=frozenset({"http", "https"}),
            resolver=resolver,
        )
        assert target.port == 8080 and target.host_header == "hooks.example.com:8080"


class TestTrustedProxiesDefaults:
    """X-Forwarded-For must not be believed unless the peer is a configured proxy."""

    @staticmethod
    def _request(peer: str, forwarded: str | None):  # noqa: ANN205
        from starlette.requests import Request

        headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
        scope = {"type": "http", "headers": headers, "client": (peer, 5000)}
        return Request(scope)

    def test_default_trusts_nobody(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app import config as config_module
        from app.deps import client_ip

        monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
        config_module.get_settings.cache_clear()
        try:
            assert config_module.get_settings().TRUSTED_PROXIES == []
            assert client_ip(self._request("10.0.0.5", "1.2.3.4")) == "10.0.0.5"
        finally:
            config_module.get_settings.cache_clear()

    def test_header_honoured_only_from_configured_proxy(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app import config as config_module
        from app.deps import client_ip

        monkeypatch.setenv("TRUSTED_PROXIES", '["10.0.0.0/8"]')
        config_module.get_settings.cache_clear()
        try:
            assert client_ip(self._request("10.0.0.5", "1.2.3.4")) == "1.2.3.4"
            # A client connecting directly cannot forge the header.
            assert client_ip(self._request("198.51.100.9", "1.2.3.4")) == "198.51.100.9"
            # Spoofed leftmost entries behind a trusted proxy are not trusted over the real hop.
            assert client_ip(self._request("10.0.0.5", "9.9.9.9, 1.2.3.4")) == "1.2.3.4"
        finally:
            config_module.get_settings.cache_clear()

    @pytest.mark.parametrize("value", ['["0.0.0.0/0"]', '["::/0"]', '["not-a-network"]'])
    def test_trust_all_and_garbage_are_refused(
        self, monkeypatch: pytest.MonkeyPatch, value: str
    ) -> None:
        from pydantic import ValidationError

        from app import config as config_module

        monkeypatch.setenv("TRUSTED_PROXIES", value)
        config_module.get_settings.cache_clear()
        try:
            with pytest.raises(ValidationError):
                config_module.get_settings()
        finally:
            config_module.get_settings.cache_clear()


class TestAuditAppendOnly:
    async def test_orm_update_and_delete_are_refused(self, session_factory) -> None:  # noqa: ANN001
        async with session_factory() as session:
            session.add(AuditLog(id="aud_append_only", action="test.created", target_type="test"))
            await session.commit()
        async with session_factory() as session:
            row = await session.get(AuditLog, "aud_append_only")
            assert row is not None
            row.action = "test.edited"
            with pytest.raises(RuntimeError, match="append-only"):
                await session.flush()
            await session.rollback()
        async with session_factory() as session:
            row = await session.get(AuditLog, "aud_append_only")
            assert row is not None and row.action == "test.created"
            await session.delete(row)
            with pytest.raises(RuntimeError, match="append-only"):
                await session.flush()
            await session.rollback()
