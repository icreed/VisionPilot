"""Generate Mosquitto's password and ACL files from the device registry.

Mosquitto reads files, not our database, so credentials become effective when these files are
regenerated and the broker is signalled to reload (``make mosquitto-config``). Revoked devices
have no hash and are omitted, which is how revocation reaches the broker.

At larger scale the same data moves to a broker plugin or EMQX with a database authenticator
(docs/HARDWARE.md, broker choice). The file generator is the cheapest option that works with a
single Mosquitto node.

Least privilege: the platform user may read only device-to-cloud topics and write only command
topics. Devices may read only their own ``cmd`` and write only their own report topics.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import sqlalchemy as sa
from visionpilot_core.devices import topics
from visionpilot_core.enums import DeviceKind, DeviceStatus

from ..config import get_settings
from ..db import session_scope
from ..models import Device
from .devices import mosquitto_password_hash


def render_passwd(platform_user: str, platform_password: str, rows: list[Device]) -> str:
    lines = [f"{platform_user}:{mosquitto_password_hash(platform_password)}"]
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


def write_files(out_dir: Path, rows: list[Device]) -> None:
    settings = get_settings()
    out_dir.mkdir(parents=True, exist_ok=True)
    passwd = out_dir / "passwd"
    passwd.write_text(render_passwd(settings.MQTT_USERNAME, settings.MQTT_PASSWORD, rows))
    passwd.chmod(0o600)
    (out_dir / "acl").write_text(render_acl(settings.MQTT_USERNAME, rows))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="infra/mosquitto/generated", type=Path)
    args = parser.parse_args()
    if not get_settings().MQTT_PASSWORD:
        raise SystemExit("MQTT_PASSWORD must be set for the platform broker user")
    rows = asyncio.run(_load_rows())
    write_files(args.out, rows)
    count = len(rows)
    print(f"wrote broker credentials and ACL for {count} device(s) to {args.out}")


if __name__ == "__main__":
    main()
