"""Platform administration: model routing.

Guarded at router level, so every route added here inherits the restriction rather than relying
on each one being annotated. This is the only surface in the product where model names appear.
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Request, status
from visionpilot_core.presets import get_preset, list_presets

from ..deps import PlatformAdminDep, SessionDep, require_platform_admin
from ..models import Event, ModelBinding
from ..schemas import (
    BindingCreate,
    BindingOut,
    BindingUpdate,
    OkResponse,
    ResolvedBindingOut,
)
from ..services import audit

log = logging.getLogger(__name__)

router = APIRouter(
    prefix="/admin/model-bindings",
    tags=["admin"],
    dependencies=[Depends(require_platform_admin)],
)


async def _event_count(session: SessionDep, binding_id: str) -> int:
    return (
        await session.execute(
            sa.select(sa.func.count(Event.id)).where(Event.model_binding_id == binding_id)
        )
    ).scalar_one()


def _binding_out(binding: ModelBinding, event_count: int) -> BindingOut:
    preset = get_preset(binding.preset_id) if binding.preset_id else None
    return BindingOut(
        id=binding.id,
        preset_id=binding.preset_id,
        preset_label=(
            preset.label
            if preset
            else (f"{binding.preset_id} (unknown)" if binding.preset_id else None)
        ),
        capability=binding.capability,
        provider=binding.provider,
        model_ref=binding.model_ref,
        params=dict(binding.params or {}),
        is_active=binding.is_active,
        version=binding.version,
        notes=binding.notes,
        scope="PRESET" if binding.preset_id else "CAPABILITY_DEFAULT",
        event_count=event_count,
    )


async def _republish_routing(request: Request) -> None:
    """Push the new routing table so the fleet picks it up without a restart."""
    cache = getattr(request.app.state, "trigger_cache", None)
    if cache is None:
        return
    try:
        await cache.publish_model_routing()
    except Exception as exc:  # noqa: BLE001
        log.warning("could not republish model routing: %s", exc)


@router.get("", response_model=list[BindingOut])
async def list_bindings(session: SessionDep, _: PlatformAdminDep) -> list[BindingOut]:
    bindings = (
        (
            await session.execute(
                sa.select(ModelBinding).order_by(
                    ModelBinding.capability,
                    ModelBinding.preset_id,
                    ModelBinding.version.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return [_binding_out(b, await _event_count(session, b.id)) for b in bindings]


@router.get("/resolved", response_model=list[ResolvedBindingOut])
async def resolved(session: SessionDep, _: PlatformAdminDep) -> list[ResolvedBindingOut]:
    """The effective routing table: what each preset resolves to right now.

    The most useful admin view, because it surfaces presets with no active binding — those
    cannot run at all, and the symptom would otherwise be alerts that silently stop arriving.
    """
    active = (
        (
            await session.execute(
                sa.select(ModelBinding)
                .where(ModelBinding.is_active.is_(True))
                .order_by(ModelBinding.version.desc())
            )
        )
        .scalars()
        .all()
    )

    out: list[ResolvedBindingOut] = []
    for preset in list_presets():
        specific = next(
            (b for b in active if b.preset_id == preset.id and b.capability is preset.capability),
            None,
        )
        fallback = next(
            (b for b in active if b.preset_id is None and b.capability is preset.capability),
            None,
        )
        chosen = specific or fallback

        out.append(
            ResolvedBindingOut(
                preset_id=preset.id,
                preset_label=preset.label,
                capability=preset.capability,
                binding_id=chosen.id if chosen else None,
                provider=chosen.provider if chosen else None,
                model_ref=chosen.model_ref if chosen else None,
                version=chosen.version if chosen else None,
                source=("PRESET_OVERRIDE" if specific else ("DEFAULT" if fallback else "UNBOUND")),
                healthy=chosen is not None,
            )
        )
    return out


@router.post("", response_model=BindingOut, status_code=status.HTTP_201_CREATED)
async def create_binding(
    body: BindingCreate,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
) -> BindingOut:
    if body.preset_id and get_preset(body.preset_id) is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown preset {body.preset_id!r}",
        )

    latest = (
        await session.execute(
            sa.select(sa.func.max(ModelBinding.version)).where(
                ModelBinding.preset_id.is_(body.preset_id)
                if body.preset_id is None
                else ModelBinding.preset_id == body.preset_id,
                ModelBinding.capability == body.capability,
            )
        )
    ).scalar_one()
    version = (latest or 0) + 1

    binding = ModelBinding(
        preset_id=body.preset_id,
        capability=body.capability,
        provider=body.provider,
        model_ref=body.model_ref,
        params=body.params or {},
        notes=body.notes,
        version=version,
        # New versions are inactive by default so a checkpoint can be staged and verified
        # before it starts serving traffic.
        is_active=body.activate,
    )
    session.add(binding)
    await session.flush()

    if body.activate:
        await _deactivate_siblings(session, binding)

    await audit.record(
        session,
        action="model_binding.created",
        target_type="model_binding",
        target_id=binding.id,
        actor_id=user.id,
        metadata={
            "presetId": body.preset_id,
            "capability": body.capability.value,
            "provider": body.provider.value,
            "modelRef": body.model_ref,
            "version": version,
            "activated": body.activate,
        },
    )
    await session.commit()
    await _republish_routing(request)
    return _binding_out(binding, 0)


@router.patch("/{binding_id}", response_model=BindingOut)
async def update_binding(
    binding_id: str,
    body: BindingUpdate,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
) -> BindingOut:
    binding = await session.get(ModelBinding, binding_id)
    if binding is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model binding not found")

    if body.model_ref is not None:
        binding.model_ref = body.model_ref
    if body.params is not None:
        binding.params = body.params
    if "notes" in body.model_fields_set:
        binding.notes = body.notes
    if body.is_active is not None:
        binding.is_active = body.is_active

    if body.is_active:
        await _deactivate_siblings(session, binding)

    await audit.record(
        session,
        action=("model_binding.activated" if body.is_active else "model_binding.updated"),
        target_type="model_binding",
        target_id=binding_id,
        actor_id=user.id,
        metadata={"fields": sorted(body.model_fields_set)},
    )
    await session.commit()
    await _republish_routing(request)
    return _binding_out(binding, await _event_count(session, binding_id))


@router.delete("/{binding_id}", response_model=OkResponse)
async def delete_binding(
    binding_id: str,
    request: Request,
    session: SessionDep,
    user: PlatformAdminDep,
) -> OkResponse:
    binding = await session.get(ModelBinding, binding_id)
    if binding is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Model binding not found")

    count = await _event_count(session, binding_id)
    # Events reference the binding that produced them. Deleting one erases the provenance
    # needed to compare model quality or justify a rollback.
    if count > 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This binding produced {count} event(s) and cannot be deleted. "
                "Deactivate it instead."
            ),
        )

    await session.delete(binding)
    await audit.record(
        session,
        action="model_binding.deleted",
        target_type="model_binding",
        target_id=binding_id,
        actor_id=user.id,
    )
    await session.commit()
    await _republish_routing(request)
    return OkResponse()


async def _deactivate_siblings(session: SessionDep, keep: ModelBinding) -> None:
    """Exactly one active binding per (preset, capability)."""
    await session.execute(
        sa.update(ModelBinding)
        .where(
            ModelBinding.id != keep.id,
            ModelBinding.capability == keep.capability,
            ModelBinding.preset_id.is_(None)
            if keep.preset_id is None
            else ModelBinding.preset_id == keep.preset_id,
            ModelBinding.is_active.is_(True),
        )
        .values(is_active=False)
    )
