"""Tier and safety rules for relay actions, independent of transport.

The device firmware enforces its own limits regardless of what the cloud says. These rules are
the cloud-side half: refuse to configure or send something the device should never be asked
to do, so a misconfiguration is caught at setup rather than at 3am.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..enums import ActionTier

#: Platform ceiling for any "on" duration, own hardware or third party.
ABSOLUTE_MAX_ON_SECONDS = 3600
DEFAULT_MAX_ON_SECONDS = 300


class SafetyError(ValueError):
    """A relay action or command violates a safety rule. Permanent, never retried."""


@dataclass(frozen=True, slots=True)
class DeviceSafety:
    fail_safe_configured: bool
    max_on_seconds: int
    requires_confirmation: bool
    revoked: bool = False


def effective_tier(base: ActionTier, device_requires_confirmation: bool) -> ActionTier:
    """PHYSICAL, escalated to HIGH_CONSEQUENCE when the device demands a human."""
    if base is ActionTier.NOTIFY:
        return base
    return ActionTier.HIGH_CONSEQUENCE if device_requires_confirmation else base


def check_tier_prerequisites(tier: ActionTier, device: DeviceSafety) -> None:
    """PHYSICAL and HIGH_CONSEQUENCE need an explicit fail-safe state and an on-time cap."""
    if device.revoked:
        raise SafetyError("Device is revoked")
    if tier in (ActionTier.PHYSICAL, ActionTier.HIGH_CONSEQUENCE):
        if not device.fail_safe_configured:
            raise SafetyError(
                "Device has no fail-safe state configured. Choose what the output does on "
                "power or connection loss before attaching an action."
            )
        if device.max_on_seconds <= 0:
            raise SafetyError("Device has no maximum on-time configured")


def resolve_duration(
    state: bool,
    requested: int | None,
    device_max_on_seconds: int,
) -> int | None:
    """Duration to send. Required for "on", capped by the device and platform ceilings.

    Turning off never carries a duration. An "on" without one is refused rather than
    defaulted: an unbounded on-time is the failure this whole module exists to prevent.
    """
    if not state:
        return None
    if requested is None or requested <= 0:
        raise SafetyError("An 'on' command requires a duration in seconds")
    return min(requested, device_max_on_seconds, ABSOLUTE_MAX_ON_SECONDS)
