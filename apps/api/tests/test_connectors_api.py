"""Connector registry, claim, heartbeat and the CONNECTOR source kind. SQLite, no network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from conftest import TEST_KEY
from httpx import AsyncClient, Response
from visionpilot_core import connector as proto
from visionpilot_core.crypto import decrypt_secret

from app.models import AuditLog, CameraSource, Connector
from app.services.flags import ensure_defaults
from app.services.trigger_cache import TriggerCache


async def _set_flag(client: AsyncClient, session_factory, on: bool) -> None:  # noqa: ANN001
    async with session_factory() as session:
        await ensure_defaults(session)
        await session.execute(
            sa.text("UPDATE feature_flags SET enabled = :v WHERE key = 'feature.connector'"),
            {"v": 1 if on else 0},
        )
        await session.commit()
    client._app.state.flags.invalidate()  # type: ignore[attr-defined]


@pytest.fixture
async def flag_on(client: AsyncClient, session_factory):  # noqa: ANN001, ANN201
    await _set_flag(client, session_factory, True)


async def _register(client: AsyncClient, headers: dict, name: str = "Site A") -> dict:
    response = await client.post("/api/connectors", json={"name": name}, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


async def _claim(client: AsyncClient, token: str) -> dict:
    response = await client.post("/api/connectors/claim", json={"token": token})
    assert response.status_code == 200, response.text
    return response.json()


def _beat(claimed: dict, **kw) -> dict:  # noqa: ANN003
    beat = proto.build_heartbeat(
        bytes.fromhex(claimed["signingKey"]),
        connector_id=claimed["connectorId"],
        version="0.1.0",
        uptime_s=10,
        **kw,
    )
    return beat.model_dump(mode="json")


class TestFlagAndRoles:
    async def test_disabled_flag_answers_404(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        await _set_flag(client, session_factory, False)
        headers = await auth(seeded["owner_email"])
        assert (await client.get("/api/connectors", headers=headers)).status_code == 404
        assert (
            await client.post("/api/connectors", json={"name": "x"}, headers=headers)
        ).status_code == 404

    async def test_member_can_list_but_not_register(self, client, seeded, auth, flag_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["member_email"])
        assert (await client.get("/api/connectors", headers=headers)).status_code == 200
        response = await client.post("/api/connectors", json={"name": "x"}, headers=headers)
        assert response.status_code == 403


class TestRegisterAndClaim:
    async def test_token_is_single_use_and_key_is_not_listed(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        token = created["token"]
        assert created["connector"]["status"] == "PENDING"

        claimed = await _claim(client, token)
        assert len(claimed["signingKey"]) == 64
        again = await client.post("/api/connectors/claim", json={"token": token})
        assert again.status_code == 404

        listing = (await client.get("/api/connectors", headers=headers)).json()
        assert listing["items"][0]["status"] == "ACTIVE"
        assert "signingKey" not in str(listing) and token not in str(listing)

        async with session_factory() as session:
            row = (await session.execute(sa.select(Connector))).scalar_one()
            assert row.registration_token_hash is None
            assert row.signing_key_encrypted != claimed["signingKey"]
            assert decrypt_secret(row.signing_key_encrypted, TEST_KEY) == claimed["signingKey"]

    async def test_unknown_and_expired_tokens_are_rejected(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        assert (
            await client.post("/api/connectors/claim", json={"token": "x" * 30})
        ).status_code == 404
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        async with session_factory() as session:
            await session.execute(
                sa.update(Connector).values(
                    registration_expires_at=datetime.now(UTC) - timedelta(minutes=1)
                )
            )
            await session.commit()
        response = await client.post("/api/connectors/claim", json={"token": created["token"]})
        assert response.status_code == 404

    async def test_registration_and_claim_are_audited(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        await _claim(client, created["token"])
        async with session_factory() as session:
            actions = set((await session.execute(sa.select(AuditLog.action))).scalars().all())
        assert {"connector.registered", "connector.claimed"} <= actions


class TestHeartbeat:
    async def _active(self, client, headers) -> dict:  # noqa: ANN001
        created = await _register(client, headers)
        return await _claim(client, created["token"])

    async def test_valid_heartbeat_marks_online_and_reply_is_signed(
        self,
        client,
        seeded,
        auth,
        flag_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        claimed = await self._active(client, headers)
        response = await client.post(
            "/api/connectors/heartbeat",
            json=_beat(claimed, queue_depth=3, capabilities=["rtsp_relay"]),
        )
        assert response.status_code == 200, response.text
        reply = proto.HeartbeatReply.model_validate(response.json())
        assert (
            proto.verify_reply(
                bytes.fromhex(claimed["signingKey"]),
                reply,
                expected_connector_id=claimed["connectorId"],
                request_ts=reply.request_ts,
            )
            is None
        )
        item = (await client.get("/api/connectors", headers=headers)).json()["items"][0]
        assert item["online"] is True
        assert item["queueDepth"] == 3 and item["capabilities"] == ["rtsp_relay"]

    async def test_bad_signature_replay_and_unknown_id_are_rejected(
        self,
        client,
        seeded,
        auth,
        flag_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        claimed = await self._active(client, headers)
        good = _beat(claimed)
        forged = dict(good, queue_depth=500)
        assert (await client.post("/api/connectors/heartbeat", json=forged)).status_code == 401

        wrong_key = proto.build_heartbeat(
            bytes.fromhex("00" * 32), connector_id=claimed["connectorId"], version="1", uptime_s=1
        ).model_dump(mode="json")
        assert (await client.post("/api/connectors/heartbeat", json=wrong_key)).status_code == 401

        assert (await client.post("/api/connectors/heartbeat", json=good)).status_code == 200
        assert (await client.post("/api/connectors/heartbeat", json=good)).status_code == 401

        unknown = proto.build_heartbeat(
            bytes.fromhex("11" * 32), connector_id="con_nope", version="1", uptime_s=1
        ).model_dump(mode="json")
        assert (await client.post("/api/connectors/heartbeat", json=unknown)).status_code == 401

    async def test_stale_timestamp_is_rejected(self, client, seeded, auth, flag_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        claimed = await self._active(client, headers)
        old = datetime.now(UTC) - timedelta(minutes=10)
        beat = proto.build_heartbeat(
            bytes.fromhex(claimed["signingKey"]),
            connector_id=claimed["connectorId"],
            version="1",
            uptime_s=1,
            now=old,
        ).model_dump(mode="json")
        assert (await client.post("/api/connectors/heartbeat", json=beat)).status_code == 401

    async def test_heartbeat_answers_401_when_flag_is_off(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        claimed = await self._active(client, headers)
        await _set_flag(client, session_factory, False)
        response = await client.post("/api/connectors/heartbeat", json=_beat(claimed))
        assert response.status_code == 401


class TestHeartbeatLimiter:
    async def test_junk_for_a_known_id_does_not_lock_out_the_real_connector(
        self,
        client,
        seeded,
        auth,
        flag_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        claimed = await _claim(client, created["token"])
        junk = {**_beat(claimed), "signature": "00" * 32}
        # More than the old per-id budget of 20: the bucket is per address now.
        for _ in range(25):
            assert (await client.post("/api/connectors/heartbeat", json=junk)).status_code == 401
        assert (
            await client.post("/api/connectors/heartbeat", json=_beat(claimed))
        ).status_code == 200


class TestRevoke:
    async def test_revoked_connector_cannot_heartbeat_and_cross_org_is_404(
        self,
        client,
        seeded,
        auth,
        flag_on,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        claimed = await _claim(client, created["token"])
        connector_id = created["connector"]["id"]

        intruder = await auth(seeded["intruder_email"])
        denied = await client.post(f"/api/connectors/{connector_id}/revoke", headers=intruder)
        assert denied.status_code == 404
        assert (await client.get("/api/connectors", headers=intruder)).json()["items"] == []

        ok = await client.post(f"/api/connectors/{connector_id}/revoke", headers=headers)
        assert ok.status_code == 200
        assert (
            await client.post("/api/connectors/heartbeat", json=_beat(claimed))
        ).status_code == 401
        item = (await client.get("/api/connectors", headers=headers)).json()["items"][0]
        assert item["status"] == "REVOKED" and item["online"] is False


class TestPagination:
    async def test_cursor_pages_cover_every_row_once(self, client, seeded, auth, flag_on) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        for i in range(5):
            await _register(client, headers, name=f"c{i}")
        seen: list[str] = []
        cursor = None
        for _ in range(5):
            params = {"limit": 2, **({"cursor": cursor} if cursor else {})}
            page = (await client.get("/api/connectors", params=params, headers=headers)).json()
            seen += [i["id"] for i in page["items"]]
            cursor = page["nextCursor"]
            if not cursor:
                break
        assert len(seen) == 5 and len(set(seen)) == 5


class TestConnectorSources:
    async def _create(self, client, headers, **body) -> Response:  # noqa: ANN001, ANN003
        payload = {
            "name": "Dock",
            "kind": "CONNECTOR",
            "streamUrl": "rtsp://admin:pw@192.168.1.20/stream",
            **body,
        }
        return await client.post("/api/sources", json=payload, headers=headers)

    async def test_requires_flag_and_connector(self, client, seeded, auth, session_factory) -> None:  # noqa: ANN001
        headers = await auth(seeded["owner_email"])
        await _set_flag(client, session_factory, False)
        response = await self._create(client, headers, connectorId="con_x")
        assert response.status_code == 404
        await _set_flag(client, session_factory, True)
        assert (await self._create(client, headers)).status_code == 422
        assert (await self._create(client, headers, connectorId="con_missing")).status_code == 422
        not_connector = await client.post(
            "/api/sources",
            json={"name": "x", "streamUrl": "rtsp://10.0.0.1/s", "connectorId": "con_x"},
            headers=headers,
        )
        assert not_connector.status_code == 422

    async def test_other_orgs_connector_is_refused(self, client, seeded, auth, flag_on) -> None:  # noqa: ANN001
        other = await _register(client, await auth(seeded["intruder_email"]))
        headers = await auth(seeded["owner_email"])
        response = await self._create(client, headers, connectorId=other["connector"]["id"])
        assert response.status_code == 422

    async def test_source_is_assigned_to_connector_via_heartbeat_only(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        claimed = await _claim(client, created["token"])
        response = await self._create(client, headers, connectorId=created["connector"]["id"])
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["kind"] == "CONNECTOR"
        assert body["connectorId"] == created["connector"]["id"]
        assert "pw" not in body["redactedUrl"]

        beat = await client.post("/api/connectors/heartbeat", json=_beat(claimed))
        sources = beat.json()["sources"]
        assert [s["source_id"] for s in sources] == [body["id"]]
        assert sources[0]["url"] == "rtsp://admin:pw@192.168.1.20/stream"

        async with session_factory() as session:
            row = (
                await session.execute(sa.select(CameraSource).where(CameraSource.id == body["id"]))
            ).scalar_one()
            assert row.connector_id == created["connector"]["id"]

    async def test_cloud_ingest_gets_no_bundle_for_connector_sources(
        self,
        client,
        seeded,
        auth,
        flag_on,
        session_factory,  # noqa: ANN001
    ) -> None:
        headers = await auth(seeded["owner_email"])
        created = await _register(client, headers)
        body = (await self._create(client, headers, connectorId=created["connector"]["id"])).json()

        class FakeRedis:
            def __init__(self) -> None:
                self.calls: list[str] = []

            async def delete(self, *_a: object) -> None:
                self.calls.append("delete")

            async def srem(self, *_a: object) -> None:
                self.calls.append("srem")

            async def set(self, *_a: object) -> None:
                self.calls.append("set")

            async def sadd(self, *_a: object) -> None:
                self.calls.append("sadd")

        class FakeBus:
            client = FakeRedis()

        cache = TriggerCache(FakeBus())  # type: ignore[arg-type]
        await cache.publish_source(body["id"])
        assert "set" not in FakeBus.client.calls and "sadd" not in FakeBus.client.calls
        assert "srem" in FakeBus.client.calls
