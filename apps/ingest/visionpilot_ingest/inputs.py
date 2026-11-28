"""ffmpeg input arguments per source kind.

Pure functions so the argument lists can be unit tested without ffmpeg installed. Only the
arguments that precede ``-i`` live here; the outputs stay in ``source_worker``.

BROWSER_CAMERA arrives as an internal RTSP URL (MediaMTX republishes the WebRTC stream), so it
uses the RTSP arguments. MJPEG and HLS URLs come from users and name servers we do not control,
so they run under an explicit protocol whitelist: an HLS playlist cannot make ffmpeg read
``file:`` or ``concat:`` entries, and a redirect cannot switch protocol.
"""

from __future__ import annotations

#: Network protocols ffmpeg may use for user supplied http(s) inputs.
HTTP_PROTOCOLS = "http,https,tcp,tls,crypto"

RTSP_KINDS = frozenset({"RTSP_DIRECT", "CONNECTOR", "EDGE_AGENT", "BROWSER_CAMERA"})

#: Microseconds before a stalled network read gives up.
IO_TIMEOUT_US = "10000000"


def input_args(kind: str, url: str, *, rtsp_transport: str) -> list[str]:
    """Arguments from the first input option through the URL, inclusive of ``-i``."""
    if kind in RTSP_KINDS:
        return ["-rtsp_transport", rtsp_transport, "-stimeout", IO_TIMEOUT_US, "-i", url]
    if kind == "HTTP_MJPEG":
        return [
            "-protocol_whitelist",
            HTTP_PROTOCOLS,
            "-f",
            "mpjpeg",
            "-rw_timeout",
            IO_TIMEOUT_US,
            "-reconnect",
            "1",
            "-reconnect_streamed",
            "1",
            "-reconnect_delay_max",
            "5",
            "-i",
            url,
        ]
    if kind == "HLS":
        return [
            "-protocol_whitelist",
            HTTP_PROTOCOLS,
            "-f",
            "hls",
            "-rw_timeout",
            IO_TIMEOUT_US,
            "-i",
            url,
        ]
    raise ValueError(f"unsupported source kind {kind!r}")
