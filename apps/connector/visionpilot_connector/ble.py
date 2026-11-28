"""BLE gateway on bleak (``BleGateway``).

The GATT layout below is the contract a VisionPilot device exposes for BLE provisioning and
readings. The firmware does not implement it yet (see apps/firmware/docs/provisioning.md), so
this client has not been run against any device or adapter. ``bleak`` is imported lazily (the
``ble`` extra); tests inject a fake module.

Security: the setup code is written first and only over the BLE link, never logged. The
provisioning payload (Wi-Fi credentials) is never logged either. A provisioning or read failure
returns ``False``/``None`` and leaves the device unchanged.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
from types import ModuleType
from typing import Any

from .gateways import BleAdvert, BleReading

log = logging.getLogger(__name__)

SERVICE_UUID = "7f4e0001-5a1b-4c2d-9e3f-0a1b2c3d4e5f"
SETUP_CODE_CHAR = "7f4e0002-5a1b-4c2d-9e3f-0a1b2c3d4e5f"
PROVISION_CHAR = "7f4e0003-5a1b-4c2d-9e3f-0a1b2c3d4e5f"
STATUS_CHAR = "7f4e0004-5a1b-4c2d-9e3f-0a1b2c3d4e5f"
REPORT_CHAR = "7f4e0005-5a1b-4c2d-9e3f-0a1b2c3d4e5f"

STATUS_OK = b"ok"
CHUNK = 180  # fits the default 247 byte MTU with headroom
MAX_REPORT_BYTES = 4000
CONNECT_TIMEOUT_S = 15.0


class BleakGateway:
    def __init__(self, module: ModuleType | None = None) -> None:
        if module is None:
            try:
                module = importlib.import_module("bleak")
            except ImportError as exc:
                raise RuntimeError("install the 'ble' extra (bleak)") from exc
        self._bleak: Any = module

    async def scan(self, seconds: float) -> list[BleAdvert]:
        found = await self._bleak.BleakScanner.discover(timeout=seconds, return_adv=True)
        adverts: list[BleAdvert] = []
        for device, adv in found.values():
            if SERVICE_UUID not in [u.lower() for u in (adv.service_uuids or [])]:
                continue
            adverts.append(BleAdvert(device.address, adv.local_name or device.name, adv.rssi))
        return sorted(adverts, key=lambda a: a.rssi, reverse=True)

    async def provision(self, address: str, setup_code: str, payload: bytes) -> bool:
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S * 2):
                async with self._bleak.BleakClient(address, timeout=CONNECT_TIMEOUT_S) as client:
                    await client.write_gatt_char(
                        SETUP_CODE_CHAR, setup_code.encode(), response=True
                    )
                    for start in range(0, len(payload), CHUNK):
                        await client.write_gatt_char(
                            PROVISION_CHAR, payload[start : start + CHUNK], response=True
                        )
                    status = bytes(await client.read_gatt_char(STATUS_CHAR))
        except Exception as exc:  # noqa: BLE001 - never leak the payload through an exception
            log.warning("BLE provisioning of %s failed: %s", address, exc.__class__.__name__)
            return False
        return status == STATUS_OK

    async def read(self, address: str) -> BleReading | None:
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S * 2):
                async with self._bleak.BleakClient(address, timeout=CONNECT_TIMEOUT_S) as client:
                    raw = bytes(await client.read_gatt_char(REPORT_CHAR))
        except Exception as exc:  # noqa: BLE001
            log.warning("BLE read of %s failed: %s", address, exc.__class__.__name__)
            return None
        return parse_report(address, raw)


def parse_report(address: str, raw: bytes) -> BleReading | None:
    """The characteristic holds the device's signed state report as JSON."""
    if len(raw) > MAX_REPORT_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("device_id"), str):
        return None
    values = {k: v for k, v in data.items() if isinstance(v, bool | int | float) and k != "ts"}
    return BleReading(address=address, device_id=data["device_id"], values=values, raw=raw)
