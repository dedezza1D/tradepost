"""Limits on the sensitive business flows (OWASP API6:2023), kept in one place.

Each flow is counted per client address and, once signed in, per account as well: the address
limit alone lets one person rotate addresses, the account limit alone lets one address rotate
throwaway accounts. Accounts younger than ``NEW_ACCOUNT_AGE`` get an extra, smaller daily quota
on the flows that bulk-created accounts abuse (spam conversations, fake listings, stock held in
checkouts). Every count is multiplied by ``rate_limit_scale`` (end-to-end tests only).
"""

import hmac
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request

from tradepost.identity.models import User
from tradepost.identity.sessions import CSRF_HEADER, load_principal
from tradepost.security.client import client_network
from tradepost.security.ratelimit import hit

MINUTE, HOUR, DAY = 60, 3600, 86400

NEW_ACCOUNT_AGE = timedelta(days=7)

# Stock denial (OWASP OAT-021): unpaid checkouts hold stock for reservation_ttl_minutes. One
# account keeps at most this many open at once, and at most this many on the same listing.
MAX_OPEN_CHECKOUTS = 3
MAX_OPEN_CHECKOUTS_PER_LISTING = 2

# Card testing (OWASP OAT-001): after this many declined card payments within the window, the
# account cannot start another payment until the oldest decline leaves the window.
MAX_CARD_DECLINES = 5
CARD_DECLINE_WINDOW = timedelta(hours=1)


@dataclass(frozen=True)
class Quota:
    limit: int
    window_seconds: int


@dataclass(frozen=True)
class Flow:
    per_address: Quota
    per_account: Quota
    # Applied on top of ``per_account`` while the account is younger than NEW_ACCOUNT_AGE.
    new_account: Quota | None = None


# The account quota matches the address quota: a person on a shared address (a carrier NAT)
# is then bound by the account, and an address cannot do more than one busy account would.
FLOWS: dict[str, Flow] = {
    "conversation_start": Flow(Quota(60, HOUR), Quota(60, HOUR), new_account=Quota(10, DAY)),
    "message": Flow(Quota(40, MINUTE), Quota(40, MINUTE)),
    "offer": Flow(Quota(30, HOUR), Quota(30, HOUR)),
    "question": Flow(Quota(20, HOUR), Quota(20, HOUR)),
    "report": Flow(Quota(20, HOUR), Quota(20, HOUR)),
    "follow": Flow(Quota(120, HOUR), Quota(120, HOUR)),
    "save": Flow(Quota(300, HOUR), Quota(300, HOUR)),
    "listing_write": Flow(Quota(60, HOUR), Quota(60, HOUR)),
    "listing_publish": Flow(Quota(60, HOUR), Quota(60, HOUR), new_account=Quota(10, DAY)),
    "checkout": Flow(Quota(30, HOUR), Quota(30, HOUR), new_account=Quota(10, DAY)),
    "payment": Flow(Quota(30, 10 * MINUTE), Quota(30, 10 * MINUTE)),
}


def is_new_account(user: User, now: datetime | None = None) -> bool:
    return (now or datetime.now(UTC)) - user.created_at < NEW_ACCOUNT_AGE


async def _signed_in_user(request: Request) -> User | None:
    """The account behind the request's session, read in a short session of its own: a route
    dependency runs before the request's session opens, so the limiter never holds two pooled
    connections at once. A request without the CSRF token is not counted against the account,
    so another site cannot use up someone's quota (the route refuses that request anyway)."""
    async with request.app.state.db.sessionmaker() as db:
        principal = await load_principal(request, db)
    if principal is None:
        return None
    sent = request.headers.get(CSRF_HEADER, "")
    if not hmac.compare_digest(sent.encode(), principal.session.csrf_token.encode()):
        return None
    return principal.user


def flow_limit(name: str) -> Callable[..., Awaitable[None]]:
    """Dependency counting one request of flow ``name`` per address and, with a session, per
    account. The address is counted first, so requests without a session are limited too."""
    flow = FLOWS[name]

    async def dependency(request: Request) -> None:
        database = request.app.state.db
        quota = flow.per_address
        await hit(
            database,
            f"{name}:ip:{client_network(request)}",
            limit=quota.limit,
            window_seconds=quota.window_seconds,
        )
        user = await _signed_in_user(request)
        if user is None:
            return
        quota = flow.per_account
        await hit(
            database,
            f"{name}:user:{user.id}",
            limit=quota.limit,
            window_seconds=quota.window_seconds,
        )
        if flow.new_account is not None and is_new_account(user):
            quota = flow.new_account
            await hit(
                database,
                f"{name}:new:{user.id}",
                limit=quota.limit,
                window_seconds=quota.window_seconds,
            )

    return dependency
