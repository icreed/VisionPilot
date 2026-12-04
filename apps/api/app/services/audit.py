"""Append-only audit trail.

Required evidence for two things: who authorised a HIGH_CONSEQUENCE action, and a tenant
demonstrating recording-consent compliance. There is deliberately no update or delete path.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from ..models import AuditLog
from ..requestid import current_request_id

log = logging.getLogger(__name__)


async def record(
    session: AsyncSession,
    *,
    action: str,
    target_type: str,
    target_id: str | None = None,
    org_id: str | None = None,
    actor_id: str | None = None,
    metadata: dict[str, Any] | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> None:
    """Write an audit row.

    Never raises. An audit write failing must not roll back the operation it describes —
    losing the log line is bad, failing a lockdown confirmation because of it is worse.
    Failures are logged at error level so they are alertable.
    """
    try:
        session.add(
            AuditLog(
                org_id=org_id,
                actor_id=actor_id,
                action=action,
                target_type=target_type,
                target_id=target_id,
                metadata_json=metadata or {},
                ip=ip,
                user_agent=user_agent,
                request_id=current_request_id(),
            )
        )
        await session.flush()
    except Exception as exc:  # noqa: BLE001
        log.error(
            "AUDIT WRITE FAILED action=%s target=%s:%s — %s",
            action,
            target_type,
            target_id,
            exc,
        )
