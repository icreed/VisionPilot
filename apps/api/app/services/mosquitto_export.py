"""Generate Mosquitto's password and ACL files from the device registry.

Mosquitto reads files, not our database, so credentials become effective when these files are
regenerated and the broker is signalled to reload. :class:`BrokerSync` does this automatically:
claim, rotate and revoke mark it dirty, and a sweep rewrites the files (atomically, only when
the content changed), runs the configured reload command and checks the files on disk. A
periodic reconcile covers a missed nudge and other API replicas. ``make mosquitto-config`` runs
the same code by hand. Revoked devices have no hash and are omitted, which is how revocation
reaches the broker.

Why files and not an auth hook (mosquitto-go-auth or an EMQX HTTP authenticator): a hook puts
the API and database on the connect path of every device, so an API deploy or database blip
would drop or refuse the whole fleet. Files keep the broker independent of the API and make a
stale broker fail towards the last known good credentials.

At larger scale the same data moves to a broker plugin or EMQX with a database authenticator
(docs/HARDWARE.md, broker choice). The file generator is the cheapest option that works with a
single Mosquitto node.

Least privilege: the platform user may read only device-to-cloud topics and write only command
topics. Devices may read only their own ``cmd`` and write only their own report topics.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import sqlalchemy as sa
from visionpilot_core.devices import topics
from visionpilot_core.enums import DeviceKind, DeviceStatus

from ..config import get_settings
from ..db import session_scope
from ..models import Device
from .devices import mosquitto_password_hash

log = logging.getLogger(__name__)


def render_passwd(platform_user: str, platform_password: str, rows: list[Device]) -> str:
    # A fixed salt per platform user keeps the file byte-identical between runs, so an unchanged
    # registry never triggers a rewrite and a broker reload. Device hashes are stored values.
    salt = hashlib.sha256(f"vp-platform:{platform_user}".encode()).digest()[:12]
    lines = [f"{platform_user}:{mosquitto_password_hash(platform_password, salt=salt)}"]
    lines += [f"{d.id}:{d.mqtt_password_hash}" for d in rows if d.mqtt_password_hash]
    return "\n".join(lines) + "\n"


def render_acl(platform_user: str, rows: list[Device]) -> str:
    blocks = [
        "\n".join(
            [
                f"user {platform_user}",
                *(f"topic read {pattern}" for pattern in topics.PLATFORM_SUBSCRIPTIONS),
                f"topic write {topics.ROOT}/+/+/{topics.CMD}",
            ]
        )
    ]
    blocks += [
        "\n".join(topics.device_acl_lines(d.org_id, d.id)) for d in rows if d.mqtt_password_hash
    ]
    return "\n\n".join(blocks) + "\n"


async def _load_rows() -> list[Device]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    sa.select(Device).where(
                        Device.kind == DeviceKind.RELAY,
                        Device.status != DeviceStatus.REVOKED,
                        Device.mqtt_password_hash.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )


def _atomic_write(path: Path, content: str, mode: int) -> None:
    """Write beside the target then rename, so the broker never reads a half written file."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_files(out_dir: Path, rows: list[Device]) -> bool:
    """Write ``passwd`` and ``acl``. Returns True when either file changed."""
    settings = get_settings()
    out_dir.mkdir(parents=True, exist_ok=True)
    files = {
        "passwd": (render_passwd(settings.MQTT_USERNAME, settings.MQTT_PASSWORD, rows), 0o600),
        "acl": (render_acl(settings.MQTT_USERNAME, rows), 0o644),
    }
    changed = False
    for name, (content, mode) in files.items():
        path = out_dir / name
        if path.exists() and path.read_text() == content:
            continue
        _atomic_write(path, content, mode)
        changed = True
    return changed


def files_match(out_dir: Path, rows: list[Device]) -> bool:
    """Read the files back and compare digests with what the registry renders now."""
    settings = get_settings()
    expected = {
        "passwd": render_passwd(settings.MQTT_USERNAME, settings.MQTT_PASSWORD, rows),
        "acl": render_acl(settings.MQTT_USERNAME, rows),
    }
    for name, content in expected.items():
        try:
            on_disk = (out_dir / name).read_text()
        except OSError:
            return False
        if hashlib.sha256(on_disk.encode()).digest() != hashlib.sha256(content.encode()).digest():
            return False
    return True


@dataclass(frozen=True, slots=True)
class SyncResult:
    changed: bool
    verified: bool
    reloaded: bool
    devices: int


async def run_reload(command: list[str]) -> bool:
    """Run the reload command as an argument list, never through a shell."""
    if not command:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            *command, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
        )
        return await asyncio.wait_for(proc.wait(), timeout=15) == 0
    except (OSError, TimeoutError) as exc:
        log.error("broker reload command failed: %s", type(exc).__name__)
        return False


class BrokerSync:
    """Keeps the broker's credential and ACL files in step with the device registry."""

    def __init__(
        self, out_dir: Path, reload_command: list[str], reconcile_seconds: int = 60
    ) -> None:
        self.out_dir = out_dir
        self.reload_command = reload_command
        self.reconcile_seconds = reconcile_seconds
        self._dirty = True
        self._last_run = 0.0
        self.last_result: SyncResult | None = None

    def mark_dirty(self) -> None:
        """Call after a claim, rotate or revoke commits."""
        self._dirty = True

    async def run_if_due(self) -> SyncResult | None:
        if not self._dirty and time.monotonic() - self._last_run < self.reconcile_seconds:
            return None
        return await self.sync()

    async def sync(self) -> SyncResult:
        self._dirty = False
        self._last_run = time.monotonic()
        try:
            rows = await _load_rows()
            changed = await asyncio.to_thread(write_files, self.out_dir, rows)
            verified = await asyncio.to_thread(files_match, self.out_dir, rows)
            reloaded = False
            if changed and verified:
                reloaded = await run_reload(self.reload_command)
                if self.reload_command and not reloaded:
                    # Files are right but the broker may still hold the old ones: retry soon.
                    self._dirty = True
                    log.warning("broker files updated but the reload was not confirmed")
            if not verified:
                self._dirty = True
                log.error("broker files on disk do not match the device registry")
        except Exception:
            self._dirty = True
            raise
        self.last_result = SyncResult(changed, verified, reloaded, len(rows))
        return self.last_result


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="infra/mosquitto/generated", type=Path)
    args = parser.parse_args()
    if not get_settings().MQTT_PASSWORD:
        raise SystemExit("MQTT_PASSWORD must be set for the platform broker user")
    rows = asyncio.run(_load_rows())
    write_files(args.out, rows)
    if not files_match(args.out, rows):
        raise SystemExit(f"files in {args.out} do not match the registry after writing")
    count = len(rows)
    print(f"wrote and verified broker credentials and ACL for {count} device(s) to {args.out}")


if __name__ == "__main__":
    main()
