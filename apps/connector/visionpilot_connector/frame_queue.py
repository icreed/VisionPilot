"""Persistent queue of selected frames that could not be uploaded (internet outage).

Bounded by count and bytes, oldest dropped first, so a long outage cannot fill the disk. Frames
are already masked when they are queued (the mask runs before selection), so the file never
holds an unmasked image of a private zone. The SQLite file is created with mode 0600.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .state_queue import open_private_db


@dataclass(frozen=True, slots=True)
class QueuedFrame:
    source_id: str
    jpeg: bytes
    motion: float


class FrameQueue:
    def __init__(
        self,
        *,
        max_items: int = 200,
        max_bytes: int = 50_000_000,
        path: Path | str = ":memory:",
    ) -> None:
        self._db = open_private_db(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS frame_queue ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL,"
            " jpeg BLOB NOT NULL, motion REAL NOT NULL, size INTEGER NOT NULL)"
        )
        self._max_items = max_items
        self._max_bytes = max_bytes
        self.dropped = 0

    def __len__(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM frame_queue").fetchone()[0])

    def bytes_used(self) -> int:
        return int(self._db.execute("SELECT COALESCE(SUM(size), 0) FROM frame_queue").fetchone()[0])

    def put(self, source_id: str, jpeg: bytes, motion: float) -> bool:
        """Queue a frame. ``False`` when a single frame exceeds the byte budget."""
        if len(jpeg) > self._max_bytes:
            self.dropped += 1
            return False
        while len(self) >= self._max_items or self.bytes_used() + len(jpeg) > self._max_bytes:
            self._db.execute("DELETE FROM frame_queue WHERE id = (SELECT MIN(id) FROM frame_queue)")
            self.dropped += 1
        self._db.execute(
            "INSERT INTO frame_queue (source_id, jpeg, motion, size) VALUES (?, ?, ?, ?)",
            (source_id, jpeg, motion, len(jpeg)),
        )
        return True

    async def drain(
        self, send: Callable[[QueuedFrame], Awaitable[None]], *, limit: int = 20
    ) -> int:
        """Send oldest first, stop at the first failure. Returns the number sent."""
        sent = 0
        while sent < limit:
            row = self._db.execute(
                "SELECT id, source_id, jpeg, motion FROM frame_queue ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                break
            try:
                await send(QueuedFrame(row[1], bytes(row[2]), float(row[3])))
            except Exception:  # noqa: BLE001 - any failure keeps the frame queued
                break
            self._db.execute("DELETE FROM frame_queue WHERE id = ?", (row[0],))
            sent += 1
        return sent
