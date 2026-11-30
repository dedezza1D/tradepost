"""The account's signed-in devices: list them and end any of them (ASVS 7.5.2).

A session is listed while it is usable: not ended, within its absolute and idle lifetimes for
the account's role (``session_limits``) and past the second factor when one is owed. Ending a
session sets ``revoked_at``, which ``load_principal`` checks on every request, so the device is
signed out from its next request on.
"""

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import ColumnElement, and_, select

from tradepost.config import get_settings
from tradepost.deps import DbSession
from tradepost.errors import NotFound
from tradepost.identity import user_agents
from tradepost.identity.models import Session, User
from tradepost.identity.schemas import SessionOut
from tradepost.identity.sessions import (
    AUTH_MFA,
    AUTH_PENDING,
    CurrentPrincipal,
    clear_cookies,
    revoke_all_sessions,
    revoke_session,
    session_limits,
)
from tradepost.security import ratelimit

router = APIRouter(
    prefix="/api/auth/sessions",
    tags=["auth"],
    dependencies=[Depends(ratelimit.rate_limit("sessions", limit=60, window_seconds=900))],
)


def _active(user: User) -> ColumnElement[bool]:
    now = datetime.now(UTC)
    absolute, idle = session_limits(get_settings(), user)
    return and_(
        Session.user_id == user.id,
        Session.revoked_at.is_(None),
        Session.expires_at > now,
        Session.auth_level > AUTH_PENDING,
        Session.last_seen_at > now - idle,
        Session.created_at > now - absolute,
    )


def _out(session: Session, current_id: uuid.UUID) -> SessionOut:
    browser, os = user_agents.describe(session.user_agent)
    return SessionOut(
        id=session.id,
        browser=browser,
        os=os,
        created_at=session.created_at,
        last_seen_at=session.last_seen_at,
        current=session.id == current_id,
        second_factor=session.auth_level >= AUTH_MFA,
    )


@router.get("")
async def list_sessions(principal: CurrentPrincipal, db: DbSession) -> list[SessionOut]:
    rows = (
        await db.execute(
            select(Session)
            .where(_active(principal.user))
            .order_by(Session.last_seen_at.desc(), Session.created_at.desc())
        )
    ).scalars()
    current = principal.session.id
    # This device first, then the others by last use.
    return sorted((_out(row, current) for row in rows), key=lambda s: not s.current)


@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def end_session(
    session_id: uuid.UUID, principal: CurrentPrincipal, response: Response, db: DbSession
) -> None:
    """End one of the account's sessions; ending this one signs this browser out."""
    found = await db.scalar(
        select(Session.id).where(Session.id == session_id, _active(principal.user))
    )
    # Another account's session gets the same answer as one that does not exist.
    if found is None:
        raise NotFound("Session not found.", code="session_not_found")
    await revoke_session(db, session_id)
    if session_id == principal.session.id:
        clear_cookies(response)


@router.post("/sign-out-others", status_code=status.HTTP_204_NO_CONTENT)
async def sign_out_others(principal: CurrentPrincipal, db: DbSession) -> None:
    """End every other session of the account, including ones still owing a second factor."""
    await revoke_all_sessions(db, principal.user.id, except_id=principal.session.id)
