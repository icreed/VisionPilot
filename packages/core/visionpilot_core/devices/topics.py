"""MQTT topic layout: ``vp/{org}/{device}/{leaf}``.

Ids are validated before they are interpolated. A topic built from an unchecked id containing
``/``, ``+`` or ``#`` would let one device's messages land on, or subscribe to, another's.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

ROOT = "vp"
CMD = "cmd"
STATE = "state"
ACK = "ack"
HEARTBEAT = "hb"
LWT = "lwt"

#: What a device may publish to. The command topic is deliberately absent.
DEVICE_PUBLISH_LEAVES = (STATE, ACK, HEARTBEAT, LWT)
INBOUND_LEAVES = frozenset(DEVICE_PUBLISH_LEAVES)

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class InvalidTopicId(ValueError):
    pass


def _check(value: str) -> str:
    if not _SAFE_ID.match(value):
        raise InvalidTopicId(f"unsafe topic segment: {value!r}")
    return value


def topic(org_id: str, device_id: str, leaf: str) -> str:
    return f"{ROOT}/{_check(org_id)}/{_check(device_id)}/{leaf}"


def cmd_topic(org_id: str, device_id: str) -> str:
    return topic(org_id, device_id, CMD)


@dataclass(frozen=True, slots=True)
class ParsedTopic:
    org_id: str
    device_id: str
    leaf: str


def parse_topic(value: str) -> ParsedTopic | None:
    """Split an inbound topic, or ``None`` if it is not a device-to-cloud topic."""
    parts = value.split("/")
    if len(parts) != 4 or parts[0] != ROOT:
        return None
    _, org_id, device_id, leaf = parts
    if leaf not in INBOUND_LEAVES:
        return None
    if not _SAFE_ID.match(org_id) or not _SAFE_ID.match(device_id):
        return None
    return ParsedTopic(org_id, device_id, leaf)


#: What the platform service subscribes to (single-level wildcards, so no deeper topics).
PLATFORM_SUBSCRIPTIONS = tuple(f"{ROOT}/+/+/{leaf}" for leaf in DEVICE_PUBLISH_LEAVES)


def device_acl_lines(org_id: str, device_id: str) -> list[str]:
    """Mosquitto ACL entries for one device: read its own cmd, write its own report topics."""
    lines = [f"user {_check(device_id)}", f"topic read {cmd_topic(org_id, device_id)}"]
    lines += [f"topic write {topic(org_id, device_id, leaf)}" for leaf in DEVICE_PUBLISH_LEAVES]
    return lines
