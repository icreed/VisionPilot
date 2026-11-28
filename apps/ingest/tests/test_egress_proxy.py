"""Egress proxy: private targets and redirects to them are refused, the vetted IP is used.

Runs a real loopback listener as the "origin". The proxy's resolver is faked so no DNS is used,
and the origin sits on 127.0.0.1, so tests that need a *reachable* origin map a public-looking
name to a documentation address and patch the connect step to the local origin.
"""

from __future__ import annotations

import asyncio

import pytest

from visionpilot_ingest.egress_proxy import EgressProxy, Refused, parse_request_head, resolve_public


def _resolver(mapping: dict[str, list[str]]):  # noqa: ANN202
    async def resolve(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise OSError("nxdomain")
        return mapping[host]

    return resolve


class TestResolve:
    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",
            "10.0.0.5",
            "192.168.1.10",
            "172.16.0.1",
            "169.254.169.254",
            "100.64.0.1",
            "0.0.0.0",
            "::1",
            "fe80::1",
            "fd00::1",
            "::ffff:10.0.0.5",
        ],
    )
    async def test_literal_internal_addresses_refused(self, address: str) -> None:
        with pytest.raises(Refused) as info:
            await resolve_public(address, 80, _resolver({}))
        assert info.value.status == 403

    async def test_name_resolving_to_internal_is_refused(self) -> None:
        resolver = _resolver({"evil.example": ["10.1.2.3"], "meta.example": ["169.254.169.254"]})
        for host in ("evil.example", "meta.example"):
            with pytest.raises(Refused):
                await resolve_public(host, 80, resolver)

    async def test_mixed_answers_are_refused(self) -> None:
        resolver = _resolver({"mixed.example": ["93.184.216.34", "127.0.0.1"]})
        with pytest.raises(Refused):
            await resolve_public("mixed.example", 80, resolver)

    async def test_public_name_returns_the_vetted_ip(self) -> None:
        resolver = _resolver({"cam.example": ["93.184.216.34", "93.184.216.35"]})
        assert await resolve_public("cam.example", 80, resolver) == "93.184.216.34"

    async def test_unresolvable_is_refused(self) -> None:
        with pytest.raises(Refused) as info:
            await resolve_public("nope.example", 80, _resolver({}))
        assert info.value.status == 502


class TestParse:
    def test_connect(self) -> None:
        method, host, port, upstream = parse_request_head(
            b"CONNECT cam.example:443 HTTP/1.1\r\nHost: cam.example:443\r\n\r\n"
        )
        assert (method, host, port, upstream) == ("CONNECT", "cam.example", 443, b"")

    def test_absolute_form_is_rewritten_to_origin_form(self) -> None:
        _, host, port, upstream = parse_request_head(
            b"GET http://cam.example:8080/a/b?x=1 HTTP/1.1\r\nHost: cam.example:8080\r\n\r\n"
        )
        assert (host, port) == ("cam.example", 8080)
        assert upstream.startswith(b"GET /a/b?x=1 HTTP/1.1\r\n")

    @pytest.mark.parametrize(
        "head",
        [
            b"GET / HTTP/1.1\r\n\r\n",
            b"GET ftp://x/ HTTP/1.1\r\n\r\n",
            b"GET http://u:p@x/ HTTP/1.1\r\n\r\n",
            b"CONNECT nohost HTTP/1.1\r\n\r\n",
            b"CONNECT x:99999 HTTP/1.1\r\n\r\n",
            b"garbage\r\n\r\n",
            b"GET http://x/ SPDY/3\r\n\r\n",
        ],
    )
    def test_bad_requests_refused(self, head: bytes) -> None:
        with pytest.raises(Refused):
            parse_request_head(head)


async def _request(proxy: EgressProxy, payload: bytes) -> bytes:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    writer.write(payload)
    await writer.drain()
    data = await asyncio.wait_for(reader.read(4096), timeout=5)
    writer.close()
    return data


class TestProxyEndToEnd:
    async def test_connect_to_private_targets_is_refused(self) -> None:
        proxy = EgressProxy(resolver=_resolver({"rebind.example": ["192.168.0.10"]}))
        await proxy.start()
        try:
            for target in ("10.0.0.5:80", "169.254.169.254:80", "rebind.example:443", "[::1]:80"):
                reply = await _request(
                    proxy, f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode()
                )
                assert reply.startswith(b"HTTP/1.1 403"), (target, reply)
        finally:
            await proxy.close()

    async def test_plain_http_to_private_target_is_refused(self) -> None:
        proxy = EgressProxy(resolver=_resolver({}))
        await proxy.start()
        try:
            reply = await _request(
                proxy, b"GET http://169.254.169.254/latest/meta-data HTTP/1.1\r\nHost: x\r\n\r\n"
            )
            assert reply.startswith(b"HTTP/1.1 403")
        finally:
            await proxy.close()

    async def test_redirect_hop_to_private_target_is_refused(self) -> None:
        """A public origin answers 302 to a private address. The client's next request through
        the proxy (what ffmpeg does) is refused at connect time."""
        origin_seen: list[bytes] = []

        async def origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            origin_seen.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(
                b"HTTP/1.1 302 Found\r\nLocation: http://10.0.0.5/secret\r\n"
                b"Content-Length: 0\r\n\r\n"
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(origin, "127.0.0.1", 0)
        origin_port = server.sockets[0].getsockname()[1]
        connected: list[tuple[str, int]] = []

        async def fake_open(host: str, port: int):  # noqa: ANN202
            connected.append((host, port))
            return await asyncio.open_connection("127.0.0.1", origin_port)

        proxy = EgressProxy(
            resolver=_resolver({"cam.example": ["93.184.216.34"]}), connector=fake_open
        )
        await proxy.start()

        try:
            first = await _request(
                proxy, b"GET http://cam.example/v HTTP/1.1\r\nHost: cam.example\r\n\r\n"
            )
            assert first.startswith(b"HTTP/1.1 302")
            # The connection used the vetted IP, not the name.
            assert connected == [("93.184.216.34", 80)]
            assert origin_seen[0].startswith(b"GET /v HTTP/1.1")
            second = await _request(
                proxy, b"GET http://10.0.0.5/secret HTTP/1.1\r\nHost: 10.0.0.5\r\n\r\n"
            )
            assert second.startswith(b"HTTP/1.1 403")
        finally:
            await proxy.close()
            server.close()
            await server.wait_closed()
