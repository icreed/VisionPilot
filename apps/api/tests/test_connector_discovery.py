"""Connector-side ONVIF discovery: signed request, scan with canned replies, signed result.

The real connector ``CloudClient`` talks to the app through the test ASGI client, so signing and
verification run on both ends. Only the multicast probe is replaced, by canned WS-Discovery
replies parsed with the shared parser. Multicast itself is unverified (docs/VERIFICATION.md).
"""

# ruff: noqa: F811 - the shared ``env`` fixture is imported and used as a parameter
from __future__ import annotations

import sqlalchemy as sa
from test_connector_channel import _enable, env  # noqa: F401
from visionpilot_connector.cloud import CloudClient
from visionpilot_connector.config import Credential
from visionpilot_connector.discovery import DiscoveryRunner
from visionpilot_core import connector as proto
from visionpilot_core.devices import protocol
from visionpilot_core.onvif_discovery import DiscoveredCamera, parse_probe_matches

from app.models import ConnectorDiscovery
from app.services import connectors as svc


def probe_match(ip: str, xaddr_host: str | None = None, name: str = "Gate") -> bytes:
    host = xaddr_host or ip
    return (
        '<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope" '
        'xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing" '
        'xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery">'
        "<e:Body><d:ProbeMatches><d:ProbeMatch>"
        f"<w:EndpointReference><w:Address>urn:uuid:{ip}</w:Address></w:EndpointReference>"
        f"<d:Scopes>onvif://www.onvif.org/name/{name}</d:Scopes>"
        f"<d:XAddrs>http://{host}/onvif/device_service</d:XAddrs>"
        "</d:ProbeMatch></d:ProbeMatches></e:Body></e:Envelope>"
    ).encode()


def canned_prober(*replies: tuple[bytes, str]):  # noqa: ANN201
    async def run(listen_seconds: float) -> list[DiscoveredCamera]:
        found = [parse_probe_matches(data, sender) for data, sender in replies]
        return [c for c in found if c is not None]

    return run


def agent_client(env: dict) -> CloudClient:  # noqa: ANN001
    credential = Credential(connector_id=env["cid"], signing_key=env["key"].hex())
    return CloudClient("", credential, client=env["client"])


async def _request(env: dict, headers: dict | None = None, **json):  # noqa: ANN001, ANN003, ANN202
    return await env["client"].post(
        f"/api/connectors/{env['cid']}/discovery",
        headers=headers or env["headers"],
        json=json or None,
    )


class TestDiscoveryRoundTrip:
    async def test_request_scan_upload_and_page_results(self, env, session_factory) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        created = await _request(env, listenSeconds=2)
        assert created.status_code == 202, created.text
        discovery_id = created.json()["id"]
        assert created.json()["status"] == "pending" and created.json()["listenSeconds"] == 2

        # One scan at a time per connector.
        assert (await _request(env)).status_code == 409

        replies = [
            (probe_match("192.168.1.30"), "192.168.1.30"),
            (probe_match("192.168.1.9", name="Dock"), "192.168.1.9"),
            (probe_match("192.168.1.50", xaddr_host="10.9.9.9"), "192.168.1.50"),  # rejected
        ]
        seen: list[float] = []

        async def prober(listen: float) -> list[DiscoveredCamera]:
            seen.append(listen)
            return await canned_prober(*replies)(listen)

        runner = DiscoveryRunner(agent_client(env), prober)
        assert await runner.run_once() == 1
        assert seen == [2.0]
        # Delivered once: a second poll has nothing.
        assert await runner.run_once() == 0

        status_row = (
            await env["client"].get(
                f"/api/connectors/{env['cid']}/discovery/{discovery_id}", headers=env["headers"]
            )
        ).json()
        assert status_row["status"] == "completed" and status_row["resultCount"] == 2

        page1 = (
            await env["client"].get(
                f"/api/connectors/{env['cid']}/discovery/{discovery_id}/cameras?limit=1",
                headers=env["headers"],
            )
        ).json()
        assert [c["address"] for c in page1["items"]] == ["192.168.1.9"]
        assert page1["items"][0]["name"] == "Dock" and page1["nextCursor"]
        page2 = (
            await env["client"].get(
                f"/api/connectors/{env['cid']}/discovery/{discovery_id}/cameras"
                f"?limit=1&cursor={page1['nextCursor']}",
                headers=env["headers"],
            )
        ).json()
        assert [c["address"] for c in page2["items"]] == ["192.168.1.30"]
        assert page2["nextCursor"] is None

        listing = (
            await env["client"].get(
                f"/api/connectors/{env['cid']}/discovery", headers=env["headers"]
            )
        ).json()
        assert [i["id"] for i in listing["items"]] == [discovery_id]
        assert listing["nextCursor"] is None

        async with session_factory() as session:
            actions = (
                (await session.execute(sa.text("SELECT action FROM audit_logs"))).scalars().all()
            )
        assert "connector.discovery_requested" in actions
        assert "connector.discovery_completed" in actions
        # A new scan is allowed again once the first completed.
        assert (await _request(env)).status_code == 202

    async def test_failed_scan_still_completes_with_nothing(self, env, session_factory) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        discovery_id = (await _request(env)).json()["id"]

        async def broken(listen: float) -> list[DiscoveredCamera]:
            raise OSError("no multicast")

        assert await DiscoveryRunner(agent_client(env), broken).run_once() == 1
        row = (
            await env["client"].get(
                f"/api/connectors/{env['cid']}/discovery/{discovery_id}", headers=env["headers"]
            )
        ).json()
        assert row["status"] == "completed" and row["resultCount"] == 0

    async def test_flag_off_and_roles(self, env, session_factory, seeded, auth) -> None:  # noqa: ANN001
        # Flag off: user routes 404 and the agent poll gets the uniform 401.
        assert (await _request(env)).status_code == 404
        poll = proto.sign_request(
            env["key"], proto.DiscoveryPoll(connector_id=env["cid"], ts=protocol.epoch())
        )
        assert (
            await env["client"].post("/api/connectors/discovery/poll", json=poll.model_dump())
        ).status_code == 401
        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        # A member cannot request a scan, anonymous cannot either.
        member = await auth(seeded["member_email"])
        assert (await _request(env, headers=member)).status_code == 403
        assert (
            await env["client"].post(f"/api/connectors/{env['cid']}/discovery")
        ).status_code in (401, 403)
        # A member can read.
        assert (
            await env["client"].get(f"/api/connectors/{env['cid']}/discovery", headers=member)
        ).status_code == 200

    async def test_tenant_isolation(self, env, session_factory, seeded, auth) -> None:  # noqa: ANN001
        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        discovery_id = (await _request(env)).json()["id"]
        other = await auth(seeded["intruder_email"])
        base = f"/api/connectors/{env['cid']}/discovery"
        client = env["client"]
        assert (await client.post(base, headers=other)).status_code == 404
        assert (await client.get(base, headers=other)).status_code == 404
        assert (await client.get(f"{base}/{discovery_id}", headers=other)).status_code == 404
        assert (
            await client.get(f"{base}/{discovery_id}/cameras", headers=other)
        ).status_code == 404

    async def test_signature_replay_and_foreign_results_are_refused(
        self,
        env,
        session_factory,
        seeded,  # noqa: ANN001
    ) -> None:
        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        discovery_id = (await _request(env)).json()["id"]
        client = env["client"]
        ts = protocol.epoch()
        poll = proto.sign_request(env["key"], proto.DiscoveryPoll(connector_id=env["cid"], ts=ts))
        bad = proto.sign_request(
            b"\x05" * 32, proto.DiscoveryPoll(connector_id=env["cid"], ts=ts + 1)
        )
        assert (
            await client.post("/api/connectors/discovery/poll", json=bad.model_dump())
        ).status_code == 401
        ok = await client.post("/api/connectors/discovery/poll", json=poll.model_dump())
        assert ok.status_code == 200 and [
            r["requestId"] if "requestId" in r else r["request_id"] for r in ok.json()["requests"]
        ] == [discovery_id]
        # The same signed poll again is a replay.
        assert (
            await client.post("/api/connectors/discovery/poll", json=poll.model_dump())
        ).status_code == 401

        # Results for an id that is not this connector's accept nothing.
        results = proto.sign_request(
            env["key"],
            proto.DiscoveryResults(
                connector_id=env["cid"],
                ts=ts + 5,
                request_id="cdv_missing",
                items=[
                    proto.DiscoveredItem(address="192.168.1.2", xaddrs=["http://192.168.1.2/x"])
                ],
            ),
        )
        reply = await client.post("/api/connectors/discovery/results", json=results.model_dump())
        assert reply.status_code == 200 and reply.json()["accepted"] == 0

    async def test_cloud_sanitises_what_the_connector_reports(self) -> None:
        items = [
            proto.DiscoveredItem(address="192.168.1.2", xaddrs=["http://192.168.1.2/onvif"]),
            # XAddr host differs from the address, credentials, bad scheme, non-IP address.
            proto.DiscoveredItem(address="192.168.1.3", xaddrs=["http://10.0.0.1/onvif"]),
            proto.DiscoveredItem(address="192.168.1.4", xaddrs=["http://u:p@192.168.1.4/x"]),
            proto.DiscoveredItem(address="192.168.1.5", xaddrs=["ftp://192.168.1.5/x"]),
            proto.DiscoveredItem(address="cam.local", xaddrs=["http://cam.local/x"]),
            proto.DiscoveredItem(address="192.168.1.2", xaddrs=["http://192.168.1.2/dup"]),
        ]
        clean = svc.sanitize_discovered(items)
        assert [c["address"] for c in clean] == ["192.168.1.2"]

    async def test_unanswered_scan_expires_and_results_are_pruned(
        self,
        env,
        session_factory,  # noqa: ANN001
    ) -> None:
        from datetime import UTC, datetime, timedelta

        await _enable(session_factory, env["client"]._app, "feature.connector_discovery")  # type: ignore[attr-defined]
        discovery_id = (await _request(env)).json()["id"]
        async with session_factory() as session:
            await svc.expire_discoveries(session, now=datetime.now(UTC) + timedelta(hours=1))
            await session.commit()
            row = await session.get(ConnectorDiscovery, discovery_id)
            assert row is not None and row.status == "expired"
            assert (
                await svc.prune_discoveries(session, now=datetime.now(UTC) + timedelta(days=2)) == 1
            )
