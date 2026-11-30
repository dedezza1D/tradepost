"""The administrators' audit trail: every decision an administrator takes is written to
``audit_events`` in the same transaction as the decision, and logged as a security event.

The reason is what the administrator wrote to justify the decision (required when a listing is
removed); ``detail`` holds the facts of the outcome (amounts, counts, previous values), never
personal data.
"""

import uuid
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.requests import Request

from tradepost.identity.models import User
from tradepost.ops.models import AuditEvent
from tradepost.security import events


async def record_admin_action(
    db: AsyncSession,
    request: Request,
    admin: User,
    action: str,
    *,
    target_type: str,
    target_id: uuid.UUID | str,
    outcome: str,
    reason: str | None = None,
    detail: dict[str, Any] | None = None,
) -> AuditEvent:
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    entry = AuditEvent(
        actor_id=admin.id,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        outcome=outcome,
        reason=reason,
        detail=detail,
        request_id=request_id,
    )
    db.add(entry)
    await db.flush()
    events.security_event(
        events.AUTHZ_ADMIN,
        request,
        user_id=admin.id,
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        outcome=outcome,
        audit_id=entry.id,
    )
    return entry
