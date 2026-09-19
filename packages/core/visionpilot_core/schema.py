"""Base model for anything that crosses into JavaScript.

Preset and action config is stored as JSON in the database and sent to the browser, where the
trigger builder renders a form from its JSON Schema. Python wants ``min_zone_overlap``; the
web app wants ``minZoneOverlap`` — and rendering a snake_case key as a form label produces
"Min_zone_overlap".

So config models are written with idiomatic Python field names and serialise with camelCase
aliases. ``populate_by_name`` stays on so both spellings parse, which means config rows
written before this convention still load.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


def to_camel(value: str) -> str:
    head, *rest = value.split("_")
    return head + "".join(part.title() for part in rest)


class CamelModel(BaseModel):
    """Idiomatic Python fields, camelCase JSON."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        # Reject unknown keys: a typo in a stored config should surface as a validation
        # error on save rather than silently doing nothing at 3am.
        extra="forbid",
    )
