"""Deploy-level egress policy for the API container.

When ``EGRESS_POLICY_ENFORCED`` is on, the network (Kubernetes NetworkPolicy, compose internal
network) must stop the API from opening outbound connections to the internet. The only way
out for a camera connection test is the shared egress proxy at ``EGRESS_PROXY_URL``, which
resolves every target and connects only to public addresses.

Two checks keep that honest:

* ``validate_proxy_url`` runs when settings load. A policy without a proxy is a config error.
* ``verify_no_direct_egress`` runs at startup. It tries a direct connection to a public canary.
  If that connection succeeds, the network does not enforce the policy and the process refuses
  to start rather than pretend it does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

CANARY_TIMEOUT_SECONDS = 3.0


class EgressPolicyError(RuntimeError):
    """The egress policy is misconfigured or not enforced by the network."""


def validate_proxy_url(url: str) -> str:
    """A usable proxy URL: http scheme, a host, a port, no credentials or path."""
    parts = urlsplit(url.strip())
    if parts.scheme != "http" or not parts.hostname:
        raise EgressPolicyError("EGRESS_PROXY_URL must be an http://host:port URL when enforced")
    if parts.username or parts.password:
        raise EgressPolicyError("EGRESS_PROXY_URL must not contain credentials")
    if parts.path not in ("", "/") or parts.query or parts.fragment:
        raise EgressPolicyError("EGRESS_PROXY_URL must be only scheme, host and port")
    try:
        port = parts.port
    except ValueError:
        raise EgressPolicyError("EGRESS_PROXY_URL has an invalid port") from None
    if port is None:
        raise EgressPolicyError("EGRESS_PROXY_URL must include a port")
    if parts.hostname in ("localhost", "127.0.0.1", "::1"):
        raise EgressPolicyError("EGRESS_PROXY_URL must be the shared proxy, not loopback")
    return url.strip().rstrip("/")


def _canary(value: str) -> tuple[str, int]:
    host, _, port = value.rpartition(":")
    if not host or not port.isdigit():
        raise EgressPolicyError("EGRESS_CANARY must be host:port")
    return host, int(port)


async def verify_no_direct_egress(
    canary: str,
    *,
    connector: Connector | None = None,
    timeout_s: float = CANARY_TIMEOUT_SECONDS,
) -> None:
    """Raise ``EgressPolicyError`` when a direct connection to ``canary`` succeeds."""
    host, port = _canary(canary)
    connect = connector or asyncio.open_connection
    try:
        _, writer = await asyncio.wait_for(connect(host, port), timeout=timeout_s)
    except (OSError, TimeoutError):
        log.info("egress policy verified: direct connection to the canary is blocked")
        return
    writer.close()
    raise EgressPolicyError(
        "EGRESS_POLICY_ENFORCED is on but the API can connect directly to the internet "
        f"({host}:{port}). Apply deploy/k8s/egress-policy.yaml or the compose internal "
        "network before enabling the policy."
    )
