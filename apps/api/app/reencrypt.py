"""Rewrite every encrypted column under the active credential key, or report what is left.

    python -m app.reencrypt            # report only: rows still on a retired or untagged key
    python -m app.reencrypt --apply    # rewrite them, then report

Retired keys stay in ``CREDENTIAL_ENCRYPTION_RETIRED_KEYS`` until a run reports zero remaining
rows per column. Only then is it safe to delete a retired key, because removing it earlier makes
every row still written with it unreadable.

Columns are found by scanning the models for names ending in ``_encrypted`` plus
``encrypted_url``, so a new encrypted column is covered without editing this file. A row that
cannot be decrypted (for example because its key was already dropped) is counted as ``failed``
and left untouched. The write is conditional on the ciphertext that was read, so a row changed
meanwhile is counted as ``skipped`` (and in ``remaining``) and the next run handles it.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession
from visionpilot_core.crypto import (
    SecretDecryptionError,
    key_id_of,
    needs_reencryption,
    reencrypt_secret,
)

from .config import get_settings
from .db import get_session_factory
from .models import Base
from .services.keyring import configure_from_settings

log = logging.getLogger(__name__)

BATCH = 500


@dataclass
class ColumnReport:
    table: str
    column: str
    scanned: int = 0
    rewritten: int = 0
    failed: int = 0
    #: Rows changed by someone else between the read and the write. Left alone, counted in
    #: ``remaining``, and picked up by the next run.
    skipped: int = 0
    #: Rows still on each key id after the run ("legacy" for untagged payloads).
    remaining: Counter[str] = field(default_factory=Counter)


def encrypted_columns() -> list[tuple[type, str]]:
    """``(model class, attribute name)`` for every encrypted column."""
    found: list[tuple[type, str]] = []
    for mapper in Base.registry.mappers:
        pk = mapper.primary_key
        if len(pk) != 1:
            continue
        for attr in mapper.column_attrs:
            name = attr.key
            if name.endswith("_encrypted") or name == "encrypted_url":
                found.append((mapper.class_, name))
    return sorted(found, key=lambda item: (item[0].__tablename__, item[1]))  # type: ignore[attr-defined]


async def run(
    session: AsyncSession, *, apply: bool, key_hex: str | None = None
) -> list[ColumnReport]:
    reports: list[ColumnReport] = []
    for model, attr in encrypted_columns():
        table = model.__tablename__  # type: ignore[attr-defined]
        pk_col: sa.Column[Any] = sa.inspect(model).primary_key[0]
        column = getattr(model, attr)
        report = ColumnReport(table=table, column=attr)
        last = None
        while True:
            stmt = sa.select(pk_col, column).where(column.is_not(None)).order_by(pk_col)
            if last is not None:
                stmt = stmt.where(pk_col > last)
            rows = (await session.execute(stmt.limit(BATCH))).all()
            if not rows:
                break
            for pk, payload in rows:
                last = pk
                report.scanned += 1
                if not needs_reencryption(payload):
                    continue
                if not apply:
                    report.remaining[key_id_of(payload) or "legacy"] += 1
                    continue
                try:
                    updated = reencrypt_secret(payload, key_hex)
                except SecretDecryptionError:
                    report.failed += 1
                    report.remaining[key_id_of(payload) or "legacy"] += 1
                    continue
                # Conditional on the value that was read: key rotation and enrolment write these
                # columns too, and a blind write would restore stale key material.
                result = await session.execute(
                    sa.update(model)
                    .where(pk_col == pk, column == payload)
                    .values({attr: updated})
                    .execution_options(synchronize_session=False)
                )
                if getattr(result, "rowcount", 0) == 1:
                    report.rewritten += 1
                else:
                    report.skipped += 1
                    report.remaining[key_id_of(payload) or "legacy"] += 1
            if apply:
                await session.commit()
        reports.append(report)
    return reports


def format_report(reports: list[ColumnReport], *, apply: bool) -> str:
    lines = []
    for r in reports:
        left = ", ".join(f"{k}={v}" for k, v in sorted(r.remaining.items())) or "none"
        lines.append(
            f"{r.table}.{r.column}: scanned={r.scanned} rewritten={r.rewritten} "
            f"failed={r.failed} skipped={r.skipped} remaining={left}"
        )
    total = sum(sum(r.remaining.values()) for r in reports)
    lines.append(
        "All rows use the active key. Retired keys can be removed."
        if total == 0
        else f"{total} row(s) still need re-encryption"
        + ("" if apply else " (run with --apply to rewrite them)")
        + ". Do not remove a retired key yet."
    )
    return "\n".join(lines)


async def _main(apply: bool) -> int:
    settings = get_settings()
    configure_from_settings(settings)
    async with get_session_factory()() as session:
        reports = await run(session, apply=apply, key_hex=settings.CREDENTIAL_ENCRYPTION_KEY)
    print(format_report(reports, apply=apply))  # noqa: T201
    return 1 if any(r.remaining for r in reports) else 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--apply", action="store_true", help="rewrite rows (default: report only)")
    raise SystemExit(asyncio.run(_main(parser.parse_args().apply)))


if __name__ == "__main__":
    main()
