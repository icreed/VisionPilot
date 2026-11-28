"""Source kinds beyond plain RTSP: URL rules, browser-camera publish tokens, MediaMTX auth.

Browser camera flow (see docs/ARCHITECTURE.md for why MediaMTX):

1. An admin creates a source of kind BROWSER_CAMERA. The API stores an internal RTSP URL
   (``MEDIAMTX_RTSP_URL`` plus the source id as path) so the ingest path needs no new code.
2. The browser asks for a publish token. It is random, stored as a SHA-256 hash, valid for
   ``PUBLISH_TOKEN_TTL_SECONDS`` and consumed by the first WHIP request that presents it.
3. MediaMTX calls ``/api/media/auth`` for every publish and read request. The hook consumes
   the token with one conditional UPDATE, so two racing requests cannot both win.
"""

from __future__ import annotations

import hmac
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import cast
from urllib.parse import quote, urlsplit

import httpx
import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import sha256_hex
from visionpilot_core.enums import SourceKind, SourceStatus

from ..config import Settings, get_settings
from ..models import CameraSource, Organization
from .flags import EvalContext, FlagService
from .netguard import UnsafeUrl, resolve_public_url

log = logging.getLogger(__name__)

BROWSER_FLAG = "feature.browser_camera"
HTTP_FLAG = "feature.http_cameras"
ONVIF_FLAG = "feature.onvif_discovery"
ONVIF_PROFILES_FLAG = "feature.onvif_profiles"
CONNECTOR_FLAG = "feature.connector"

#: Flag that must be on before a source of this kind can be created.
KIND_FLAGS: dict[SourceKind, str] = {
    SourceKind.BROWSER_CAMERA: BROWSER_FLAG,
    SourceKind.HTTP_MJPEG: HTTP_FLAG,
    SourceKind.HLS: HTTP_FLAG,
    SourceKind.CONNECTOR: CONNECTOR_FLAG,
}

RTSP_KINDS = frozenset({SourceKind.RTSP_DIRECT, SourceKind.CONNECTOR, SourceKind.EDGE_AGENT})
HTTP_KINDS = frozenset({SourceKind.HTTP_MJPEG, SourceKind.HLS})

#: MediaMTX path of a browser camera. Equal to the source id, which is generated server side.
_PATH_RE = re.compile(r"^src_[A-Za-z0-9_-]{1,64}$")


def check_url_syntax(kind: SourceKind, url: str) -> str:
    """Scheme allow-list per kind. Raises ``ValueError``. Returns the stripped URL."""
    value = url.strip()
    scheme = value.split(":", 1)[0].lower()
    allowed = ("http", "https") if kind in HTTP_KINDS else ("rtsp", "rtsps")
    if scheme not in allowed or not value[len(scheme) :].startswith("://"):
        names = " or ".join(f"{s}://" for s in allowed)
        raise ValueError(f"Stream URL must start with {names}")
    try:
        parts = urlsplit(value)
        parts.port  # noqa: B018 - raises ValueError when malformed
    except ValueError:
        raise ValueError("Stream URL is malformed") from None
    if not parts.hostname:
        raise ValueError("Stream URL must include a host")
    return value


async def check_http_url_public(url: str) -> None:
    """SSRF guard for MJPEG and HLS: the worker fetches this URL, so it must be public.

    Resolved once here. The ingest worker resolves again when ffmpeg connects, so a DNS
    rebinding gap remains; ffmpeg is also started with a protocol whitelist. Both are listed
    in docs/SECURITY.md. Credentials in the URL are rejected by the guard.
    """
    await resolve_public_url(url, schemes=frozenset({"http", "https"}))


async def flag_on(
    flags: FlagService, session: AsyncSession, org_id: str, user_id: str | None, key: str
) -> bool:
    plan = (
        await session.execute(sa.select(Organization.plan).where(Organization.id == org_id))
    ).scalar_one_or_none()
    return await flags.is_enabled(
        session, key, EvalContext(user_id=user_id, org_id=org_id, plan=plan)
    )


def browser_camera_configured(settings: Settings | None = None) -> bool:
    s = settings or get_settings()
    return bool(s.MEDIAMTX_READ_PASSWORD and s.MEDIAMTX_HOOK_SECRET and s.MEDIAMTX_WHIP_URL)


def internal_rtsp_url(source_id: str, settings: Settings | None = None) -> str:
    """URL the ingest workers read. Credentials are percent-encoded into the userinfo."""
    s = settings or get_settings()
    base = urlsplit(s.MEDIAMTX_RTSP_URL)
    user = quote(s.MEDIAMTX_READ_USER, safe="")
    password = quote(s.MEDIAMTX_READ_PASSWORD, safe="")
    return f"{base.scheme}://{user}:{password}@{base.netloc}/{source_id}"


def whip_url(source_id: str, settings: Settings | None = None) -> str:
    s = settings or get_settings()
    return f"{s.MEDIAMTX_WHIP_URL.rstrip('/')}/{source_id}/whip"


# ---------------------------------------------------------------- publish tokens


def _now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime | None) -> datetime | None:
    # SQLite returns naive datetimes; PostgreSQL returns aware ones.
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value


async def mint_publish_token(
    session: AsyncSession, source: CameraSource, settings: Settings | None = None
) -> tuple[str, datetime]:
    """Replace any earlier token. Returns the plaintext once and its expiry."""
    s = settings or get_settings()
    token = secrets.token_urlsafe(32)
    expires = _now() + timedelta(seconds=s.PUBLISH_TOKEN_TTL_SECONDS)
    source.publish_token_hash = sha256_hex(token)
    source.publish_token_expires_at = expires
    source.publish_token_used_at = None
    source.publish_token_used_ip = None
    await session.flush()
    return token, expires


async def revoke_publish_token(session: AsyncSession, source: CameraSource) -> None:
    source.publish_token_hash = None
    source.publish_token_expires_at = None
    source.publish_token_used_at = None
    source.publish_token_used_ip = None
    await session.flush()


async def consume_publish_token(
    session: AsyncSession, source_id: str, token: str, ip: str, settings: Settings | None = None
) -> bool:
    """True when ``token`` may publish to ``source_id`` now.

    The first presentation wins through a conditional UPDATE. A repeat from the same address
    inside the grace window is accepted, because a WHIP session sends more than one request
    (offer, ICE candidates, teardown). Anything else is refused.
    """
    s = settings or get_settings()
    digest = sha256_hex(token)
    now = _now()
    claimed = await session.execute(
        sa.update(CameraSource)
        .where(
            CameraSource.id == source_id,
            CameraSource.kind == SourceKind.BROWSER_CAMERA,
            CameraSource.status != SourceStatus.DISABLED,
            CameraSource.publish_token_hash == digest,
            CameraSource.publish_token_expires_at > now,
            CameraSource.publish_token_used_at.is_(None),
        )
        .values(publish_token_used_at=now, publish_token_used_ip=ip)
    )
    if cast(CursorResult, claimed).rowcount == 1:
        return True

    row = (
        await session.execute(
            sa.select(
                CameraSource.publish_token_hash,
                CameraSource.publish_token_used_at,
                CameraSource.publish_token_used_ip,
                CameraSource.status,
            ).where(CameraSource.id == source_id, CameraSource.kind == SourceKind.BROWSER_CAMERA)
        )
    ).one_or_none()
    if row is None or row.status is SourceStatus.DISABLED:
        return False
    used_at = _aware(row.publish_token_used_at)
    return bool(
        row.publish_token_hash
        and hmac.compare_digest(row.publish_token_hash, digest)
        and used_at is not None
        and row.publish_token_used_ip == ip
        and now - used_at <= timedelta(seconds=s.PUBLISH_TOKEN_GRACE_SECONDS)
    )


# ---------------------------------------------------------------- MediaMTX


def path_is_source_id(path: str) -> bool:
    return bool(_PATH_RE.match(path))


def secrets_equal(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


async def kick_publisher(source_id: str, settings: Settings | None = None) -> bool:
    """Best effort: ask MediaMTX to drop the live WebRTC session on this path.

    Not exercised against a real MediaMTX here. The token is already revoked, so a failure
    only means an open session lingers until the browser stops.
    """
    s = settings or get_settings()
    if not s.MEDIAMTX_API_URL or not s.MEDIAMTX_API_PASSWORD:
        return False
    base = s.MEDIAMTX_API_URL.rstrip("/")
    auth = httpx.BasicAuth(s.MEDIAMTX_API_USER, s.MEDIAMTX_API_PASSWORD)
    try:
        async with httpx.AsyncClient(timeout=3.0, auth=auth) as client:
            listing = await client.get(f"{base}/v3/webrtcsessions/list")
            listing.raise_for_status()
            for item in listing.json().get("items", []):
                if item.get("path") == source_id and item.get("id"):
                    kicked = await client.post(f"{base}/v3/webrtcsessions/kick/{item['id']}")
                    kicked.raise_for_status()
        return True
    except (httpx.HTTPError, ValueError) as exc:
        log.warning("could not kick publisher on %s: %s", source_id, exc)
        return False


__all__ = [
    "BROWSER_FLAG",
    "HTTP_FLAG",
    "HTTP_KINDS",
    "KIND_FLAGS",
    "ONVIF_FLAG",
    "RTSP_KINDS",
    "UnsafeUrl",
    "browser_camera_configured",
    "check_http_url_public",
    "check_url_syntax",
    "consume_publish_token",
    "flag_on",
    "internal_rtsp_url",
    "kick_publisher",
    "mint_publish_token",
    "path_is_source_id",
    "revoke_publish_token",
    "secrets_equal",
    "whip_url",
]
