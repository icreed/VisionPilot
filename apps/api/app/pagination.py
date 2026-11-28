"""Keyset (cursor) pagination shared by every list endpoint.

Offset pagination degrades linearly with depth and skips or repeats rows when data arrives
between requests. Keyset pagination seeks straight to the last row seen using an index on
``(sort, id)``, so page 1 and page 10,000 cost the same.

The cursor is opaque to clients: base64url of a JSON payload ``{v: [sort, id], f: filter-hash}``
followed by an HMAC. The signature makes tampering detectable (400) rather than letting a crafted
cursor probe arbitrary positions, and the filter hash rejects a cursor replayed against a
different filter set.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any, Generic, TypeVar

import sqlalchemy as sa
from fastapi import HTTPException, status
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.schema import CamelModel

from .config import get_settings

DEFAULT_LIMIT = 50
MAX_LIMIT = 200

T = TypeVar("T")


class Page(CamelModel, Generic[T]):  # noqa: UP046 - pydantic generic base
    """Response envelope: ``{items, nextCursor}``. No total by default (it costs a full scan)."""

    items: list[T]
    next_cursor: str | None = Field(default=None)


def clamp_limit(
    limit: int | None, *, default: int = DEFAULT_LIMIT, maximum: int = MAX_LIMIT
) -> int:
    """Clamp rather than reject, so a client asking for 10,000 gets a full legal page."""
    if limit is None:
        return default
    return max(1, min(int(limit), maximum))


def filter_hash(**filters: Any) -> str:
    """Stable short hash of the active filters, bound into the cursor."""
    canonical = json.dumps(
        {k: filters[k] for k in sorted(filters) if filters[k] is not None},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:12]


def _sign(payload: bytes) -> str:
    key = get_settings().JWT_SECRET.encode()
    return hmac.new(key, payload, hashlib.sha256).hexdigest()[:24]


def _encode_value(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"t": value.isoformat()}
    return value


def _decode_value(value: Any) -> Any:
    if isinstance(value, dict) and "t" in value:
        parsed = datetime.fromisoformat(value["t"])
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return value


def encode_cursor(sort_value: Any, row_id: str, fhash: str = "") -> str:
    body = json.dumps({"v": [_encode_value(sort_value), row_id], "f": fhash}, separators=(",", ":"))
    raw = body.encode()
    token = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    return f"{token}.{_sign(raw)}"


def decode_cursor(cursor: str, fhash: str = "") -> tuple[Any, str]:
    """Validate and unpack a cursor. Any defect raises HTTP 400."""
    bad = HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid cursor")
    try:
        token, signature = cursor.rsplit(".", 1)
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except Exception:  # noqa: BLE001
        raise bad from None

    if not hmac.compare_digest(signature, _sign(raw)):
        raise bad
    try:
        data = json.loads(raw)
        sort_value, row_id = data["v"]
        if data["f"] != fhash or not isinstance(row_id, str):
            raise bad
        return _decode_value(sort_value), row_id
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001
        raise bad from None


def keyset_clause(sort_col: Any, id_col: Any, anchor: tuple[Any, str], *, descending: bool = True):
    """Rows strictly after ``anchor`` in ``(sort, id)`` order.

    Written as an explicit OR/AND instead of a row-value comparison so it behaves the same on
    SQLite and Postgres and Postgres can still use the composite index.
    """
    sort_value, row_id = anchor
    if descending:
        return sa.or_(sort_col < sort_value, sa.and_(sort_col == sort_value, id_col < row_id))
    return sa.or_(sort_col > sort_value, sa.and_(sort_col == sort_value, id_col > row_id))


async def paginate(
    session: AsyncSession,
    query: sa.Select,
    *,
    sort_col: Any,
    id_col: Any,
    limit: int | None,
    cursor: str | None,
    key_of: Callable[[Any], tuple[Any, str]],
    descending: bool = True,
    filters: dict[str, Any] | None = None,
) -> tuple[Sequence[Any], str | None]:
    """Run ``query`` one page at a time. Returns ``(rows, next_cursor)``.

    ``key_of`` maps a result row to its ``(sort_value, id)`` so this works for plain entity
    selects and for aggregate selects that return tuples. The caller supplies org scoping and
    filters in ``query``; this adds only ordering, the cursor predicate and the limit.
    """
    size = clamp_limit(limit)
    fhash = filter_hash(**(filters or {}))

    if cursor:
        query = query.where(
            keyset_clause(sort_col, id_col, decode_cursor(cursor, fhash), descending=descending)
        )

    order = (sort_col.desc(), id_col.desc()) if descending else (sort_col.asc(), id_col.asc())
    result = (await session.execute(query.order_by(*order).limit(size + 1))).all()
    has_more = len(result) > size
    rows = result[:size]

    next_cursor = None
    if has_more and rows:
        sort_value, row_id = key_of(rows[-1])
        next_cursor = encode_cursor(sort_value, row_id, fhash)
    return rows, next_cursor


def set_next_cursor(response, next_cursor: str | None) -> None:  # noqa: ANN001
    """For endpoints whose body must stay a bare array: expose the cursor as a header."""
    if next_cursor:
        response.headers["X-Next-Cursor"] = next_cursor
