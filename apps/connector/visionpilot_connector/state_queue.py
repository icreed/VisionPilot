"""Bounded, persistent queue of device state waiting for the cloud. State only, never commands.

Used while the internet is down. Two guards keep commands out: the topic leaf must be one a
device publishes (``state``, ``ack``, ``hb``, ``lwt``), and a payload shaped like a command
envelope is refused even under a state topic. There is no method that returns anything but
queued state, so flushing after an outage cannot replay a command.

Items live in SQLite (stdlib). Pass a file path to survive a connector restart during an
outage, or leave it as ``:memory:`` for tests. The file is created with mode 0600 because it
holds device reports. When full, the oldest item is dropped: newer state supersedes it.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError
from visionpilot_core.devices import topics
from visionpilot_core.devices.protocol import CommandEnvelope


class QueueRefused(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class StateItem:
    org_id: str
    device_id: str
    leaf: str
    payload: bytes
    received_at: int


def open_private_db(path: Path | str) -> sqlite3.Connection:
    """Open a SQLite file readable by the connector user only."""
    if str(path) != ":memory:":
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT, 0o600))
    conn = sqlite3.connect(str(path), isolation_level=None)
    if str(path) != ":memory:":
        conn.execute("PRAGMA journal_mode=WAL")
    return conn


class StateQueue:
    def __init__(self, max_items: int = 5000, path: Path | str = ":memory:") -> None:
        self._db = open_private_db(path)
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS state_queue ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, org_id TEXT NOT NULL, device_id TEXT NOT NULL,"
            " leaf TEXT NOT NULL, payload BLOB NOT NULL, received_at INTEGER NOT NULL)"
        )
        self._max = max_items
        self.dropped = 0

    def __len__(self) -> int:
        return int(self._db.execute("SELECT COUNT(*) FROM state_queue").fetchone()[0])

    def put(self, topic: str, payload: bytes, *, received_at: int) -> StateItem:
        parsed = topics.parse_topic(topic)
        if parsed is None:
            raise QueueRefused("not a device state topic")
        if _looks_like_command(payload):
            raise QueueRefused("payload is a command, not state")
        item = StateItem(parsed.org_id, parsed.device_id, parsed.leaf, payload, received_at)
        overflow = len(self) - self._max + 1
        if overflow > 0:
            self._db.execute(
                "DELETE FROM state_queue WHERE id IN "
                "(SELECT id FROM state_queue ORDER BY id LIMIT ?)",
                (overflow,),
            )
            self.dropped += overflow
        self._db.execute(
            "INSERT INTO state_queue (org_id, device_id, leaf, payload, received_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (item.org_id, item.device_id, item.leaf, item.payload, item.received_at),
        )
        return item

    async def flush(
        self, send: Callable[[list[StateItem]], Awaitable[None]], *, batch: int = 100
    ) -> int:
        """Send in order. A failed batch stays queued. Returns the number sent."""
        sent = 0
        while True:
            rows = self._db.execute(
                "SELECT id, org_id, device_id, leaf, payload, received_at FROM state_queue"
                " ORDER BY id LIMIT ?",
                (batch,),
            ).fetchall()
            if not rows:
                return sent
            chunk = [StateItem(r[1], r[2], r[3], bytes(r[4]), r[5]) for r in rows]
            try:
                await send(chunk)
            except Exception:  # noqa: BLE001 - any send failure leaves the batch queued
                return sent
            self._db.execute(
                f"DELETE FROM state_queue WHERE id IN ({','.join('?' * len(rows))})",
                [r[0] for r in rows],
            )
            sent += len(rows)


def _looks_like_command(payload: bytes) -> bool:
    try:
        data = json.loads(payload)
    except ValueError:
        return False
    if not isinstance(data, dict):
        return False
    if "action" in data and "params" in data:
        return True
    try:
        CommandEnvelope.model_validate(data)
    except ValidationError:
        return False
    return True
