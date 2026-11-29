"""Ingest worker tests.

The import test exists because of a real break: moving `Bus` into the shared contracts
package left three stale `from .bus import Bus` statements behind. Nothing type-checked it
and nothing imported those modules during the build, so the worker would have failed at
container start rather than in CI. Importing every module is cheap insurance against a
whole class of refactor damage in a language without a compiler.

Run: pytest apps/ingest
"""

from __future__ import annotations

import importlib
import pathlib
import time

import numpy as np
import pytest

MODULES = [
    "visionpilot_ingest.config",
    "visionpilot_ingest.storage",
    "visionpilot_ingest.inputs",
    "visionpilot_ingest.motion",
    "visionpilot_ingest.tamper",
    "visionpilot_ingest.ring_buffer",
    "visionpilot_ingest.source_worker",
    "visionpilot_ingest.clip_worker",
    "visionpilot_ingest.main",
]


@pytest.mark.parametrize("module", MODULES)
def test_module_imports(module: str) -> None:
    importlib.import_module(module)


def test_bus_comes_from_shared_contracts() -> None:
    """One Bus implementation, in the shared package — not a per-worker copy."""
    from visionpilot_core import Bus as SharedBus

    from visionpilot_ingest import main

    assert main.Bus is SharedBus


class TestMotionGate:
    """Stage 0 is the gate that makes the GPU budget work; its behaviour is load-bearing."""

    @staticmethod
    def _gate():
        from visionpilot_ingest.motion import MotionGate

        return MotionGate(threshold=0.004, pixel_delta=22, analysis_width=320)

    @staticmethod
    def _blank() -> np.ndarray:
        return np.zeros((720, 1280, 3), dtype=np.uint8)

    def test_warmup_suppresses_early_frames(self) -> None:
        """Without this, every reconnect emits a burst of false candidates."""
        gate = self._gate()
        moving = self._blank()
        moving[300:600, 400:800] = 255

        passed, score = gate.passes(moving)
        assert passed is False
        assert score == 0.0

    def test_static_scene_does_not_trip(self) -> None:
        gate = self._gate()
        blank = self._blank()
        for _ in range(6):
            gate.score(blank)

        passed, score = gate.passes(blank)
        assert passed is False
        assert score == pytest.approx(0.0, abs=1e-6)

    def test_large_change_trips(self) -> None:
        gate = self._gate()
        blank = self._blank()
        for _ in range(6):
            gate.score(blank)

        moving = blank.copy()
        moving[300:600, 400:800] = 255
        passed, score = gate.passes(moving)

        assert passed is True
        assert score > 0.01

    def test_reset_clears_background(self) -> None:
        """A reconnect means the old view is stale; keeping it would fire false positives."""
        gate = self._gate()
        blank = self._blank()
        for _ in range(6):
            gate.score(blank)

        gate.reset()
        moving = blank.copy()
        moving[300:600, 400:800] = 255
        passed, _ = gate.passes(moving)
        assert passed is False, "post-reset frames must be treated as warm-up again"


class TestRingBuffer:
    """Clip quality is the most visible part of the product, and it all comes from here."""

    @staticmethod
    def _ring(tmp_path: pathlib.Path):
        from visionpilot_ingest.ring_buffer import RingBuffer

        ring = RingBuffer(str(tmp_path), "src_1", retention_seconds=30, segment_seconds=2)
        ring.prepare()
        return ring

    @staticmethod
    def _write_segments(ring, now: int, count: int = 20) -> None:
        for index in range(count):
            start = now - (count - index) * 2
            (pathlib.Path(ring.dir) / f"seg_{start}.ts").write_bytes(b"x" * 10)

    def test_parses_epoch_from_filename(self, tmp_path: pathlib.Path) -> None:
        ring = self._ring(tmp_path)
        now = int(time.time())
        self._write_segments(ring, now)

        segments = ring.list_segments()
        assert len(segments) == 20
        assert all(s.duration_ms == 2000 for s in segments)

    def test_ignores_unparseable_filenames(self, tmp_path: pathlib.Path) -> None:
        ring = self._ring(tmp_path)
        (pathlib.Path(ring.dir) / "seg_notanumber.ts").write_bytes(b"x")
        (pathlib.Path(ring.dir) / "seg_1700000000.ts").write_bytes(b"x")

        assert len(ring.list_segments()) == 1

    def test_window_selection_is_ordered(self, tmp_path: pathlib.Path) -> None:
        """Out-of-order concat produces scrambled video, so ordering is not cosmetic."""
        ring = self._ring(tmp_path)
        now = int(time.time())
        self._write_segments(ring, now)

        center_ms = (now - 6) * 1000
        covering = ring.segments_covering(center_ms - 5000, center_ms + 5000)

        assert 5 <= len(covering) <= 7
        starts = [s.start_ms for s in covering]
        assert starts == sorted(starts)

    def test_window_outside_buffer_returns_nothing(self, tmp_path: pathlib.Path) -> None:
        """A clip requested after the buffer rolled over must fail, not return junk."""
        ring = self._ring(tmp_path)
        now = int(time.time())
        self._write_segments(ring, now)

        ancient = (now - 3600) * 1000
        assert ring.segments_covering(ancient, ancient + 10_000) == []

    def test_prune_keeps_recent_and_drops_old(self, tmp_path: pathlib.Path) -> None:
        ring = self._ring(tmp_path)
        now = int(time.time())
        self._write_segments(ring, now)  # spans 40s, retention is 30s

        removed = ring.prune()
        remaining = ring.list_segments()

        assert removed > 0
        assert len(remaining) > 0
        cutoff_ms = int(time.time() * 1000) - 30_000
        assert all(s.end_ms >= cutoff_ms for s in remaining)

    def test_prepare_wipes_stale_segments(self, tmp_path: pathlib.Path) -> None:
        """Segments from a previous process would splice into the wrong moment."""
        ring = self._ring(tmp_path)
        (pathlib.Path(ring.dir) / "seg_1700000000.ts").write_bytes(b"x")
        assert len(ring.list_segments()) == 1

        ring.prepare()
        assert ring.list_segments() == []


class TestInputArgs:
    """Argument building only. ffmpeg itself is not run here."""

    @staticmethod
    def _args(kind: str, url: str) -> list[str]:
        from visionpilot_ingest.inputs import input_args

        return input_args(kind, url, rtsp_transport="tcp", egress_proxy="http://127.0.0.1:9")

    @pytest.mark.parametrize("kind", ["RTSP_DIRECT", "CONNECTOR", "EDGE_AGENT", "BROWSER_CAMERA"])
    def test_rtsp_kinds_keep_transport_and_timeout(self, kind: str) -> None:
        args = self._args(kind, "rtsp://h/s")
        assert args[:2] == ["-rtsp_transport", "tcp"]
        assert "-stimeout" in args
        assert args[-2:] == ["-i", "rtsp://h/s"]

    def test_mjpeg_uses_whitelist_and_demuxer(self) -> None:
        args = self._args("HTTP_MJPEG", "http://cam.example.com/video")
        assert args[args.index("-protocol_whitelist") + 1] == "http,https,tcp,tls,crypto"
        assert args[args.index("-f") + 1] == "mpjpeg"
        assert args[-2:] == ["-i", "http://cam.example.com/video"]

    def test_hls_whitelist_excludes_local_protocols(self) -> None:
        args = self._args("HLS", "https://cam.example.com/live.m3u8")
        allowed = args[args.index("-protocol_whitelist") + 1].split(",")
        assert "file" not in allowed
        assert "concat" not in allowed
        assert args[args.index("-f") + 1] == "hls"
        assert args.index("-protocol_whitelist") < args.index("-i")

    def test_unknown_kind_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            self._args("NOPE", "x")

    def test_old_bundle_without_kind_defaults_to_rtsp(self) -> None:
        from visionpilot_core import TriggerBundle

        bundle = TriggerBundle.model_validate(
            {
                "source_id": "s",
                "org_id": "o",
                "stream_url": "rtsp://h/s",
                "sample_fps": 1,
                "burst_fps": 2,
                "revision": 1,
            }
        )
        assert bundle.kind == "RTSP_DIRECT"


class TestHttpInputsRequireProxy:
    def test_http_kinds_fail_closed_without_the_egress_proxy(self) -> None:
        from visionpilot_ingest.inputs import input_args

        for kind in ("HTTP_MJPEG", "HLS"):
            with pytest.raises(ValueError):
                input_args(kind, "http://cam.example.com/x", rtsp_transport="tcp")

    @pytest.mark.parametrize("kind", ["HTTP_MJPEG", "HLS"])
    def test_proxy_option_precedes_input(self, kind: str) -> None:
        from visionpilot_ingest.inputs import input_args

        args = input_args(
            kind,
            "http://cam.example.com/x",
            rtsp_transport="tcp",
            egress_proxy="http://127.0.0.1:9",
        )
        assert args[args.index("-http_proxy") + 1] == "http://127.0.0.1:9"
        assert args.index("-http_proxy") < args.index("-i")
