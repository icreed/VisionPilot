"""Ingest supervisor.

Owns a set of cameras, one asyncio task each, plus the clip worker. Which cameras a
replica owns is decided by consistent hashing over ``vp:sources:active`` — see
``_should_own``. That keeps assignment stable as replicas scale without needing a
coordinator or a lock service: adding a replica moves roughly 1/N of cameras, and no
camera is ever picked up by two replicas at once.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import signal
import sys
from collections.abc import Awaitable
from typing import cast

from visionpilot_core import (
    Bus,
    ConsumerGroups,
    RedisKeys,
    SourceControl,
    Streams,
)
from visionpilot_core.telemetry import (
    extract_trace_context,
    init_tracing,
    serve_metrics_from_env,
    span,
)

from .clip_worker import ClipWorker
from .config import settings
from .source_worker import SourceWorker
from .storage import Storage

log = logging.getLogger("visionpilot.ingest")

# Replica identity. On Railway/Kubernetes these come from the platform; locally a
# single replica is the default.
REPLICA_INDEX = int(os.getenv("REPLICA_INDEX", "0"))
REPLICA_COUNT = max(1, int(os.getenv("REPLICA_COUNT", "1")))


class IngestSupervisor:
    def __init__(self) -> None:
        self.bus = Bus(settings.REDIS_URL)
        self.storage = Storage(
            endpoint=settings.S3_ENDPOINT,
            region=settings.S3_REGION,
            bucket=settings.S3_BUCKET,
            access_key=settings.S3_ACCESS_KEY_ID,
            secret_key=settings.S3_SECRET_ACCESS_KEY,
        )
        self.workers: dict[str, SourceWorker] = {}
        self.tasks: dict[str, asyncio.Task[None]] = {}
        self.owned: set[str] = set()
        self.clip_worker = ClipWorker(self.bus, self.storage, self.owned)
        self._stop = asyncio.Event()

    # ---------------- sharding ----------------

    def _should_own(self, source_id: str) -> bool:
        """Stable hash-based assignment.

        MD5 of the id rather than Python's ``hash``, which is randomised per process by
        PYTHONHASHSEED and would give different replicas different answers for the same
        camera — some cameras watched twice, others not at all.
        """
        if REPLICA_COUNT == 1:
            return True
        digest = hashlib.md5(source_id.encode()).digest()
        return (int.from_bytes(digest[:4], "big") % REPLICA_COUNT) == REPLICA_INDEX

    # ---------------- reconciliation ----------------

    async def reconcile(self) -> None:
        """Bring running tasks in line with the active source set."""
        try:
            active: set[str] = set(
                await cast(
                    "Awaitable[set[str]]", self.bus.client.smembers(RedisKeys.ACTIVE_SOURCES)
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.error("could not read active sources: %s", exc)
            return

        desired = {s for s in active if self._should_own(s)}

        for source_id in desired - set(self.tasks):
            await self._start_source(source_id)

        for source_id in set(self.tasks) - desired:
            await self._stop_source(source_id)

        # Reap tasks that exited on their own (unrecoverable error) so the next
        # reconcile restarts them.
        for source_id, task in list(self.tasks.items()):
            if task.done():
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    task.result()
                log.warning("source %s task exited; will restart", source_id)
                self.tasks.pop(source_id, None)
                self.workers.pop(source_id, None)
                self.owned.discard(source_id)

    async def _start_source(self, source_id: str) -> None:
        log.info("adopting source %s", source_id)
        worker = SourceWorker(source_id, self.bus, self.storage)
        self.workers[source_id] = worker
        self.owned.add(source_id)
        self.tasks[source_id] = asyncio.create_task(worker.run(), name=f"source:{source_id}")

    async def _stop_source(self, source_id: str) -> None:
        log.info("releasing source %s", source_id)
        self.owned.discard(source_id)
        worker = self.workers.pop(source_id, None)
        task = self.tasks.pop(source_id, None)
        if worker is not None:
            await worker.stop()
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # ---------------- control stream ----------------

    async def _control_loop(self) -> None:
        """React to configuration changes without waiting for the reconcile tick."""
        await self.bus.ensure_group(Streams.SOURCE_CONTROL, ConsumerGroups.INGEST_CONTROL)
        consumer = f"ingest-ctl-{REPLICA_INDEX}"

        while not self._stop.is_set():
            try:
                messages = await self.bus.read_group(
                    Streams.SOURCE_CONTROL,
                    ConsumerGroups.INGEST_CONTROL,
                    consumer,
                    count=32,
                    block_ms=5000,
                )
                for message_id, fields in messages:
                    try:
                        control = Bus.decode(SourceControl, fields)
                        with span("ingest.control", parent=extract_trace_context(fields)):
                            await self._apply_control(control)
                    except Exception as exc:  # noqa: BLE001
                        log.error("bad source-control message %s: %s", message_id, exc)
                    finally:
                        await self.bus.ack(
                            Streams.SOURCE_CONTROL,
                            ConsumerGroups.INGEST_CONTROL,
                            message_id,
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.error("control loop error: %s", exc)
                await asyncio.sleep(2)

    async def _apply_control(self, control: SourceControl) -> None:
        if not self._should_own(control.source_id):
            return

        if control.action == "REMOVE":
            if control.source_id in self.tasks:
                await self._stop_source(control.source_id)
            return

        # UPSERT / RELOAD_TRIGGERS: the worker's housekeeping loop notices the bundle
        # revision change and restarts capture itself, so there is nothing to do beyond
        # adopting a camera we do not yet run.
        if control.source_id not in self.tasks:
            await self._start_source(control.source_id)

    # ---------------- run ----------------

    async def _reconcile_loop(self) -> None:
        while not self._stop.is_set():
            await self.reconcile()
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=15)
            except TimeoutError:
                continue

    async def run(self) -> None:
        log.info(
            "ingest supervisor starting (replica %d of %d)",
            REPLICA_INDEX,
            REPLICA_COUNT,
        )

        tasks = [
            asyncio.create_task(self._reconcile_loop(), name="reconcile"),
            asyncio.create_task(self._control_loop(), name="control"),
            asyncio.create_task(self.clip_worker.run(), name="clips"),
        ]

        await self._stop.wait()
        log.info("shutting down…")

        await self.clip_worker.stop()
        for source_id in list(self.tasks):
            await self._stop_source(source_id)

        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.bus.close()

    def request_stop(self) -> None:
        self._stop.set()


def run() -> None:
    logging.basicConfig(
        level=getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        stream=sys.stdout,
    )

    init_tracing("visionpilot-ingest")
    serve_metrics_from_env()
    supervisor = IngestSupervisor()

    async def main() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            # Graceful shutdown matters here: SIGKILL would leave ffmpeg children
            # orphaned and their ring-buffer directories on disk.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, supervisor.request_stop)
        await supervisor.run()

    asyncio.run(main())


if __name__ == "__main__":
    run()
