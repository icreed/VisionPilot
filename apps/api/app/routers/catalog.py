"""Capability catalog: what the trigger builder can offer.

Both lists come straight from the registries in ``visionpilot_core``, so a newly registered
preset or action appears in the UI with no API change and no frontend change. The
``configJsonSchema`` each entry carries is what the dynamic config form renders from.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from visionpilot_core.actions import describe_actions
from visionpilot_core.presets import describe_presets

from ..deps import require_member

router = APIRouter(
    prefix="/catalog",
    tags=["catalog"],
    dependencies=[Depends(require_member)],
)


@router.get("")
async def full_catalog() -> dict[str, Any]:
    """Both lists in one round trip, which is what the builder actually needs."""
    return {"presets": describe_presets(), "actions": describe_actions()}


@router.get("/presets")
async def presets() -> dict[str, Any]:
    return {"presets": describe_presets()}


@router.get("/actions")
async def actions() -> dict[str, Any]:
    return {"actions": describe_actions()}
