"""Inference worker entrypoint."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

from visionpilot_core.telemetry import init_tracing, serve_metrics_from_env

from .config import settings
from .worker import InferenceWorker

log = logging.getLogger("visionpilot.inference")


def run() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )

    init_tracing("visionpilot-inference")
    serve_metrics_from_env()
    worker = InferenceWorker()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, worker.stop_sync)
        log.info(
            "device=%s batch=%d window=%dms",
            settings.INFERENCE_DEVICE,
            settings.INFERENCE_BATCH_SIZE,
            settings.BATCH_WINDOW_MS,
        )
        await worker.run()

    asyncio.run(main())


if __name__ == "__main__":
    run()
