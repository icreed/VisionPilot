"""ONVIF media profiles and stream URIs.

Three SOAP calls against a camera: ``GetCapabilities`` on the device service to find the media
service, ``GetProfiles`` and ``GetStreamUri`` on the media service. The builders and parsers
are pure and tested on canned SOAP. The network part goes through :func:`safe_request`, so the
SSRF guard applies: only public addresses are reachable from the API. A camera on a private LAN
needs the on-site connector (not built, see docs/VERIFICATION.md).

Trust model for what a camera returns:

* The reply is rejected if it contains a DOCTYPE or ENTITY declaration or is over 256 KiB.
* The media service address and every stream URI must point at the same host as the address the
  user gave. A hostile camera cannot send the server to a third host. A stream URI with another
  host is rewritten to the camera host (cameras behind NAT often report their LAN address),
  keeping port and path.
* Stream URIs must be ``rtsp`` or ``rtsps``. Userinfo is stripped.
* Passwords are used for the WS-Security digest only. They are never logged or returned.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import os
import re
import xml.etree.ElementTree as ET  # noqa: S405 - DOCTYPE and ENTITY are rejected first
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit
from xml.sax.saxutils import escape

from visionpilot_core.devices.adapters import HttpRequest, HttpResponse

MAX_REPLY = 256 * 1024
MAX_PROFILES = 32
MAX_FIELD = 120

NS_S = "http://www.w3.org/2003/05/soap-envelope"
NS_TDS = "http://www.onvif.org/ver10/device/wsdl"
NS_TRT = "http://www.onvif.org/ver10/media/wsdl"
NS_TT = "http://www.onvif.org/ver10/schema"
NS_WSSE = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd"
NS_WSU = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd"
PASSWORD_DIGEST = "http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest"

_FORBIDDEN = re.compile(rb"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)
_TOKEN = re.compile(r"^[A-Za-z0-9_.:\-]{1,64}$")


class OnvifError(Exception):
    """The camera answered something unusable. The message is safe to show the user."""


@dataclass(frozen=True, slots=True)
class MediaProfile:
    token: str
    name: str
    codec: str | None
    width: int | None
    height: int | None
    fps: float | None
    stream_uri: str | None = None


# ---------------------------------------------------------------- request building


def security_header(
    username: str,
    password: str,
    *,
    nonce: bytes | None = None,
    created: datetime | None = None,
) -> str:
    """WS-Security UsernameToken with a digest: ``b64(sha1(nonce + created + password))``."""
    raw_nonce = nonce if nonce is not None else os.urandom(16)
    stamp = (created or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    digest = base64.b64encode(
        hashlib.sha1(raw_nonce + stamp.encode() + password.encode()).digest()  # noqa: S324 - mandated by the ONVIF spec
    ).decode()
    return (
        f'<Security xmlns="{NS_WSSE}" xmlns:u="{NS_WSU}">'
        "<UsernameToken>"
        f"<Username>{escape(username)}</Username>"
        f'<Password Type="{PASSWORD_DIGEST}">{digest}</Password>'
        f"<Nonce>{base64.b64encode(raw_nonce).decode()}</Nonce>"
        f"<u:Created>{stamp}</u:Created>"
        "</UsernameToken></Security>"
    )


def envelope(body: str, username: str | None = None, password: str | None = None) -> bytes:
    header = (
        f"<s:Header>{security_header(username, password)}</s:Header>"
        if username and password is not None
        else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<s:Envelope xmlns:s="{NS_S}">{header}<s:Body>{body}</s:Body></s:Envelope>'
    ).encode()


GET_CAPABILITIES = f'<GetCapabilities xmlns="{NS_TDS}"><Category>Media</Category></GetCapabilities>'
GET_PROFILES = f'<GetProfiles xmlns="{NS_TRT}"/>'


def get_stream_uri(profile_token: str) -> str:
    if not _TOKEN.match(profile_token):
        raise OnvifError("unexpected profile token")
    return (
        f'<GetStreamUri xmlns="{NS_TRT}"><StreamSetup>'
        f'<Stream xmlns="{NS_TT}">RTP-Unicast</Stream>'
        f'<Transport xmlns="{NS_TT}"><Protocol>RTSP</Protocol></Transport>'
        f"</StreamSetup><ProfileToken>{escape(profile_token)}</ProfileToken></GetStreamUri>"
    )


# ---------------------------------------------------------------- parsing


def _parse(payload: bytes) -> ET.Element:
    if len(payload) > MAX_REPLY or _FORBIDDEN.search(payload):
        raise OnvifError("the camera sent an unacceptable reply")
    try:
        return ET.fromstring(payload)  # noqa: S314 - see module docstring
    except ET.ParseError:
        raise OnvifError("the camera sent a reply that is not valid XML") from None


def _fault(root: ET.Element) -> str | None:
    fault = root.find(f".//{{{NS_S}}}Fault")
    if fault is None:
        return None
    text = " ".join(t.strip() for t in fault.itertext() if t.strip())
    return text[:200] or "fault"


def _same_host(url: str, host: str) -> bool:
    try:
        candidate = urlsplit(url).hostname
    except ValueError:
        return False
    if not candidate:
        return False
    try:
        return ipaddress.ip_address(candidate) == ipaddress.ip_address(host)
    except ValueError:
        return candidate.lower() == host.lower()


def parse_media_xaddr(payload: bytes, device_host: str) -> str | None:
    """Media service URL from a GetCapabilitiesResponse, only if it is on the camera's host."""
    root = _parse(payload)
    if (fault := _fault(root)) is not None:
        raise OnvifError(f"the camera refused the request: {fault}")
    node = root.find(f".//{{{NS_TT}}}Media/{{{NS_TT}}}XAddr")
    value = (node.text or "").strip() if node is not None else ""
    parts = urlsplit(value) if value else None
    if not value or parts is None or parts.scheme not in ("http", "https") or parts.username:
        return None
    return value[:500] if _same_host(value, device_host) else None


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def parse_profiles(payload: bytes) -> list[MediaProfile]:
    root = _parse(payload)
    if (fault := _fault(root)) is not None:
        raise OnvifError(f"the camera refused the request: {fault}")
    out: list[MediaProfile] = []
    for node in root.iter(f"{{{NS_TRT}}}Profiles"):
        token = node.get("token", "")
        if not _TOKEN.match(token):
            continue
        name = (node.findtext(f"{{{NS_TT}}}Name") or token).strip()[:MAX_FIELD]
        enc = node.find(f"{{{NS_TT}}}VideoEncoderConfiguration")
        codec = width = height = fps = None
        if enc is not None:
            codec = (enc.findtext(f"{{{NS_TT}}}Encoding") or "").strip().upper()[:16] or None
            width = _int(enc.findtext(f"{{{NS_TT}}}Resolution/{{{NS_TT}}}Width"))
            height = _int(enc.findtext(f"{{{NS_TT}}}Resolution/{{{NS_TT}}}Height"))
            rate = enc.findtext(f"{{{NS_TT}}}RateControl/{{{NS_TT}}}FrameRateLimit")
            try:
                fps = float(rate) if rate else None
            except ValueError:
                fps = None
        out.append(MediaProfile(token, name, codec, width, height, fps))
        if len(out) >= MAX_PROFILES:
            break
    return out


def clean_stream_uri(uri: str, camera_host: str) -> str | None:
    """RTSP only, no userinfo, host forced to the camera's own."""
    try:
        parts = urlsplit(uri.strip())
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("rtsp", "rtsps") or not parts.hostname:
        return None
    host = camera_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{port}" if port else host
    return urlunsplit((parts.scheme.lower(), netloc, parts.path or "/", parts.query, ""))[:500]


def parse_stream_uri(payload: bytes, camera_host: str) -> str | None:
    root = _parse(payload)
    if (fault := _fault(root)) is not None:
        raise OnvifError(f"the camera refused the request: {fault}")
    node = root.find(f".//{{{NS_TRT}}}MediaUri/{{{NS_TT}}}Uri")
    return (
        clean_stream_uri(node.text or "", camera_host) if node is not None and node.text else None
    )


# ---------------------------------------------------------------- network


Sender = Callable[[HttpRequest], Awaitable[HttpResponse]]


async def _call(
    sender: Sender, url: str, body: str, username: str | None, password: str | None
) -> bytes:
    response = await sender(
        HttpRequest(
            method="POST",
            url=url,
            headers={"Content-Type": "application/soap+xml; charset=utf-8"},
            body=envelope(body, username, password),
        )
    )
    if response.status == 401:
        raise OnvifError("the camera rejected the username or password")
    if response.status >= 400 and not response.body:
        raise OnvifError(f"the camera answered HTTP {response.status}")
    return response.body


async def fetch_profiles(
    device_xaddr: str,
    username: str | None,
    password: str | None,
    sender: Sender,
) -> list[MediaProfile]:
    """Profiles with stream URIs for the camera at ``device_xaddr``.

    ``sender`` must enforce the SSRF guard (``safe_request`` does). A profile whose stream URI
    cannot be read is returned without one rather than failing the whole list.
    """
    parts = urlsplit(device_xaddr)
    host = parts.hostname
    if parts.scheme not in ("http", "https") or not host or parts.username:
        raise OnvifError("the camera address must be an http or https URL without credentials")

    caps = await _call(sender, device_xaddr, GET_CAPABILITIES, username, password)
    media_url = parse_media_xaddr(caps, host) or device_xaddr
    profiles = parse_profiles(await _call(sender, media_url, GET_PROFILES, username, password))
    result: list[MediaProfile] = []
    for profile in profiles:
        try:
            reply = await _call(
                sender, media_url, get_stream_uri(profile.token), username, password
            )
            uri = parse_stream_uri(reply, host)
        except OnvifError:
            uri = None
        result.append(
            MediaProfile(
                profile.token,
                profile.name,
                profile.codec,
                profile.width,
                profile.height,
                profile.fps,
                uri,
            )
        )
    return result
