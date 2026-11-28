"""Generate Mosquitto's password and ACL files from the device registry.

Mosquitto reads files, not our database, so credentials become effective when these files are
regenerated and the broker is signalled to reload. :class:`BrokerSync` does this automatically:
claim, rotate and revoke mark it dirty, and a sweep rewrites the files (atomically, only when
the content changed), runs the configured reload command and checks the files on disk. A
periodic reconcile covers a missed nudge. ``make mosquitto-config`` runs the same code by hand.
Revoked devices are omitted, which is how revocation reaches the files, and their certificate
serials go into the CRL. Closing the live connection is a separate step, see below.

Several API replicas may run this. A lease (:mod:`.leases`, Redis in production) lets one
replica sync at a time, a shared change counter wakes the holder after a claim, rotate or revoke
on any replica, and every step is idempotent: the output is a pure function of the registry, files
are replaced atomically, and the broker is reloaded only when content changed. The sync
directory must be a volume all participating replicas can write, or only some replicas get
``MQTT_SYNC_DIR``. After the files are reloaded, devices with ``mqtt_disconnect_pending`` have
their live connection closed through :class:`.broker_control.BrokerControl`; the flag clears
only on success, so a failed attempt is retried by whichever replica holds the lease next.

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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import sqlalchemy as sa
from visionpilot_core.devices import topics
from visionpilot_core.enums import DeviceKind, DeviceStatus

from ..config import get_settings
from ..db import session_scope
from ..models import Device
from .broker_control import BrokerControl
from .device_certs import (
    CertIssuer,
    FileCaIssuer,
    crl_is_current,
    parse_revoked_entry,
    revoked_entry_expired,
)
from .devices import mosquitto_password_hash
from .leases import Lease

log = logging.getLogger(__name__)


def render_passwd(platform_user: str, platform_password: str, rows: list[Device]) -> str:
    # A fixed salt per platform user keeps the file byte-identical between runs, so an unchanged
    # registry never triggers a rewrite and a broker reload. Device hashes are stored values.
    salt = hashlib.sha256(f"vp-platform:{platform_user}".encode()).digest()[:12]
    lines = [f"{platform_user}:{mosquitto_password_hash(platform_password, salt=salt)}"]
    # Certificate devices authenticate by certificate on the cert listener and have no password.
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
        "\n".join(topics.device_acl_lines(d.org_id, d.id))
        for d in rows
        if d.mqtt_password_hash or d.mqtt_cert_fingerprint
    ]
    return "\n\n".join(blocks) + "\n"


async def _load_rows() -> list[Device]:
    async with session_scope() as session:
        return list(
            (
                await session.execute(
                    sa.select(Device)
                    .where(
                        Device.kind == DeviceKind.RELAY,
                        Device.status != DeviceStatus.REVOKED,
                        sa.or_(
                            Device.mqtt_password_hash.is_not(None),
                            Device.mqtt_cert_fingerprint.is_not(None),
                        ),
                    )
                    .order_by(Device.id)
                )
            )
            .scalars()
            .all()
        )


async def _prune_revoked_serials(now: datetime | None = None) -> int:
    """Drop serials of certificates that have expired. The broker rejects those by expiry.

    Reads ids and lists without locks, then locks and commits one device at a time, and only
    for devices that actually hold an expired entry.
    """
    now = now or datetime.now(UTC)
    async with session_scope() as session:
        candidates = [
            device_id
            for device_id, entries in (
                await session.execute(
                    sa.select(Device.id, Device.mqtt_revoked_cert_serials).where(
                        Device.kind == DeviceKind.RELAY
                    )
                )
            ).all()
            if any(revoked_entry_expired(entry, now) for entry in (entries or []))
        ]
    removed = 0
    for device_id in candidates:
        async with session_scope() as session:
            # Row lock, so a rotation appending a serial at the same time is not overwritten.
            device = (
                await session.execute(
                    sa.select(Device).where(Device.id == device_id).with_for_update()
                )
            ).scalar_one_or_none()
            if device is None:
                continue
            entries = list(device.mqtt_revoked_cert_serials or [])
            kept = [entry for entry in entries if not revoked_entry_expired(entry, now)]
            if len(kept) != len(entries):
                device.mqtt_revoked_cert_serials = kept
                removed += len(entries) - len(kept)
    return removed


async def _load_revoked_serials() -> list[str]:
    """Every certificate serial that must be on the CRL, sorted for a stable output."""
    async with session_scope() as session:
        lists = (
            (
                await session.execute(
                    sa.select(Device.mqtt_revoked_cert_serials).where(
                        Device.kind == DeviceKind.RELAY
                    )
                )
            )
            .scalars()
            .all()
        )
    return sorted({parse_revoked_entry(entry)[0] for entries in lists for entry in (entries or [])})


async def _load_pending_disconnects() -> list[tuple[str, int]]:
    async with session_scope() as session:
        return [
            (row[0], row[1])
            for row in (
                await session.execute(
                    sa.select(Device.id, Device.mqtt_disconnect_version)
                    .where(Device.mqtt_disconnect_pending.is_(True))
                    .order_by(Device.id)
                )
            ).all()
        ]


async def _clear_pending_disconnect(device_id: str, version: int) -> None:
    """Clear the flag only when no newer disconnect was requested since ``version`` was read."""
    async with session_scope() as session:
        await session.execute(
            sa.update(Device)
            .where(Device.id == device_id, Device.mqtt_disconnect_version == version)
            .values(mqtt_disconnect_pending=False)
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


def write_crl(
    out_dir: Path, serials: list[str], issuer: CertIssuer | None, now: datetime | None = None
) -> bool:
    """Write ``crl.pem`` when the revoked set changed or the CRL is near expiry."""
    if issuer is None:
        return False
    path = out_dir / "crl.pem"
    if crl_is_current(path, serials, now=now):
        return False
    _atomic_write(path, issuer.build_crl(serials, now=now).decode(), 0o644)
    return True


def write_files(
    out_dir: Path,
    rows: list[Device],
    serials: list[str] | None = None,
    issuer: CertIssuer | None = None,
) -> bool:
    """Write ``passwd``, ``acl`` and the CRL. Returns True when any file changed."""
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
    if write_crl(out_dir, serials or [], issuer):
        changed = True
    return changed


def files_match(
    out_dir: Path,
    rows: list[Device],
    serials: list[str] | None = None,
    issuer: CertIssuer | None = None,
) -> bool:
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
    return issuer is None or crl_is_current(out_dir / "crl.pem", serials or [])


@dataclass(frozen=True, slots=True)
class SyncResult:
    changed: bool
    verified: bool
    reloaded: bool
    devices: int
    disconnected: int = 0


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


LEASE_NAME = "broker-sync"
LEASE_TTL_SECONDS = 60
FlagCheck = Callable[[str], Awaitable[bool]]

FLAG_LEASE = "feature.broker_sync_lease"
FLAG_DISCONNECT = "feature.broker_live_disconnect"


async def _always_on(_key: str) -> bool:
    return True


@dataclass(slots=True)
class BrokerSync:
    """Keeps the broker's credential, ACL and CRL files in step with the device registry."""

    out_dir: Path
    reload_command: list[str]
    reconcile_seconds: int = 60
    lease: Lease | None = None
    control: BrokerControl | None = None
    issuer: CertIssuer | None = None
    flag: FlagCheck = _always_on
    last_result: SyncResult | None = None
    _dirty: bool = field(default=True, init=False)
    _last_run: float = field(default=0.0, init=False)
    _seen_generation: int = field(default=-1, init=False)

    def mark_dirty(self) -> None:
        """Call after a claim, rotate or revoke commits."""
        self._dirty = True

    async def announce(self) -> None:
        """Mark dirty here and tell the lease holder, which may be another replica."""
        self._dirty = True
        if self.lease is not None:
            try:
                await self.lease.bump(LEASE_NAME)
            except Exception as exc:  # noqa: BLE001 - the reconcile pass is the fallback
                log.warning("could not announce a broker change: %s", type(exc).__name__)

    async def _generation(self) -> int:
        if self.lease is None:
            return self._seen_generation
        try:
            return await self.lease.generation(LEASE_NAME)
        except Exception:  # noqa: BLE001
            return self._seen_generation

    async def run_if_due(self) -> SyncResult | None:
        due = time.monotonic() - self._last_run >= self.reconcile_seconds
        if not (self._dirty or due or await self._generation() != self._seen_generation):
            return None
        return await self.sync()

    async def sync(self) -> SyncResult | None:
        """One sync pass. ``None`` when another replica holds the lease."""
        token: str | None = None
        use_lease = self.lease is not None and await self.flag(FLAG_LEASE)
        if use_lease:
            assert self.lease is not None  # noqa: S101 - narrowing for the type checker
            token = await self.lease.acquire(LEASE_NAME, LEASE_TTL_SECONDS)
            if token is None:
                return None
        try:
            return await self._sync_locked()
        finally:
            if use_lease and token is not None:
                assert self.lease is not None  # noqa: S101
                try:
                    await self.lease.release(LEASE_NAME, token)
                except Exception as exc:  # noqa: BLE001 - the TTL frees it
                    log.warning("could not release the broker sync lease: %s", type(exc).__name__)

    async def _sync_locked(self) -> SyncResult:
        self._dirty = False
        self._last_run = time.monotonic()
        # Read the counter before the registry, so a change that lands mid-sync triggers a rerun.
        self._seen_generation = await self._generation()
        try:
            try:
                await _prune_revoked_serials()
            except Exception as exc:  # noqa: BLE001 - pruning is housekeeping, never blocks sync
                log.warning("revoked serial prune failed: %s", type(exc).__name__)
            rows = await _load_rows()
            serials = await _load_revoked_serials()
            if self.issuer is None and (serials or any(d.mqtt_cert_fingerprint for d in rows)):
                # Without the device CA this replica cannot refresh crl.pem. An expired CRL makes
                # the broker refuse every certificate client, so this must not go unnoticed.
                log.error("certificate devices exist but this replica has no device CA: CRL stale")
            changed = await asyncio.to_thread(write_files, self.out_dir, rows, serials, self.issuer)
            verified = await asyncio.to_thread(
                files_match, self.out_dir, rows, serials, self.issuer
            )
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
            disconnected = 0
            # Only after the files are in place and the reload was not left unconfirmed,
            # otherwise the client reconnects on the old credentials.
            if verified and not self._dirty:
                disconnected = await self._disconnect_pending()
        except Exception:
            self._dirty = True
            raise
        self.last_result = SyncResult(changed, verified, reloaded, len(rows), disconnected)
        return self.last_result

    async def _disconnect_pending(self) -> int:
        if self.control is None or not await self.flag(FLAG_DISCONNECT):
            return 0
        closed = 0
        for device_id, version in await _load_pending_disconnects():
            if await self.control.disconnect(device_id):
                await _clear_pending_disconnect(device_id, version)
                closed += 1
            else:
                self._dirty = True
                log.warning("broker disconnect for %s not confirmed, will retry", device_id)
        return closed


def build_issuer() -> CertIssuer | None:
    """The device CA, when configured. Needed to issue certificates and to sign the CRL."""
    settings = get_settings()
    if not (settings.DEVICE_CA_CERT_FILE and settings.DEVICE_CA_KEY_FILE):
        return None
    return FileCaIssuer(settings.DEVICE_CA_CERT_FILE, settings.DEVICE_CA_KEY_FILE)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="infra/mosquitto/generated", type=Path)
    args = parser.parse_args()
    if not get_settings().MQTT_PASSWORD:
        raise SystemExit("MQTT_PASSWORD must be set for the platform broker user")
    rows = asyncio.run(_load_rows())
    serials = asyncio.run(_load_revoked_serials())
    issuer = build_issuer()
    write_files(args.out, rows, serials, issuer)
    if not files_match(args.out, rows, serials, issuer):
        raise SystemExit(f"files in {args.out} do not match the registry after writing")
    count = len(rows)
    crl = f" and a CRL with {len(serials)} serial(s)" if issuer else ""
    print(f"wrote and verified broker credentials and ACL{crl} for {count} device(s) to {args.out}")


if __name__ == "__main__":
    main()
