"""ffmpeg input arguments per source kind.

Pure functions so the argument lists can be unit tested without ffmpeg installed. Only the
arguments that precede ``-i`` live here; the outputs stay in ``source_worker``.

BROWSER_CAMERA arrives as an internal RTSP URL (MediaMTX republishes the WebRTC stream), so it
uses the RTSP arguments. MJPEG and HLS URLs come from users and name servers we do not control,
so they run under an explicit protocol whitelist (an HLS playlist cannot make ffmpeg read
``file:`` or ``concat:`` entries) and through the loopback ``EgressProxy``, which checks every
connection ffmpeg makes, including redirects and HLS segments, against the public-address rule.
"""

from __future__ import annotations

#: Network protocols ffmpeg may use for user supplied http(s) inputs.
HTTP_PROTOCOLS = "http,https,tcp,tls,crypto"

HTTP_KINDS = frozenset({"HTTP_MJPEG", "HLS"})

RTSP_KINDS = frozenset({"RTSP_DIRECT", "CONNECTOR", "EDGE_AGENT", "BROWSER_CAMERA"})

#: Microseconds before a stalled network read gives up.
IO_TIMEOUT_US = "10000000"


def input_args(
    kind: str, url: str, *, rtsp_transport: str, egress_proxy: str | None = None
) -> list[str]:
    """Arguments from the first input option through the URL, inclusive of ``-i``.

    MJPEG and HLS need ``egress_proxy`` (the loopback ``EgressProxy`` URL). Without it the call
    fails instead of letting ffmpeg connect directly.
    """
    if kind in HTTP_KINDS:
        if not egress_proxy:
            raise ValueError(f"{kind} sources require the egress proxy")
        return _http_args(kind, url, egress_proxy)
    if kind in RTSP_KINDS:
        return ["-rtsp_transport", rtsp_transport, "-stimeout", IO_TIMEOUT_US, "-i", url]
    raise ValueError(f"unsupported source kind {kind!r}")


def _http_args(kind: str, url: str, proxy: str) -> list[str]:
    if kind == "HTTP_MJPEG":
        return [
            "-http_proxy",
            proxy,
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
    return [
        "-http_proxy",
        proxy,
        "-protocol_whitelist",
        HTTP_PROTOCOLS,
        "-f",
        "hls",
        "-rw_timeout",
        IO_TIMEOUT_US,
        "-i",
        url,
    ]
