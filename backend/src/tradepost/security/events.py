"""Security events: one log line per event that matters for detecting or investigating an
attack, named after the OWASP Logging Vocabulary where it has a name for it.

Every event carries the account and the session (their internal ids, never the session token),
the client IP and the request id, which ties it to the access log. Each one is also counted per
minute (``ops/metrics.py``) for the alert rules in ``ops/service.py``.

Only identifiers and short labels go in: never a password, token, one-time or recovery code, an
e-mail address or anything typed by the user. Fields whose name suggests such a value are
dropped, and values are limited to ids, numbers, booleans and short strings.
"""

import re
import uuid
from typing import Any, Literal

import structlog
from starlette.requests import Request

from tradepost.logs import get_logger
from tradepost.ops.metrics import collector
from tradepost.security.client import client_ip

log = get_logger("tradepost.security")

# Authentication
LOGIN_SUCCESS = "authn_login_success"
LOGIN_FAIL = "authn_login_fail"
LOGIN_LOCK = "authn_login_lock"
LOGOUT = "authn_logout"
PASSWORD_CHANGE = "authn_password_change"  # noqa: S105 (event names, not passwords)
PASSWORD_CHANGE_FAIL = "authn_password_change_fail"  # noqa: S105
PASSWORD_RESET_FAIL = "authn_password_reset_fail"  # noqa: S105
MFA_ENABLED = "authn_mfa_enabled"
MFA_DISABLED = "authn_mfa_disabled"
MFA_FAIL = "authn_mfa_fail"
MFA_LOCK = "authn_mfa_lock"
MFA_RECOVERY_CODES = "authn_mfa_recovery_codes_replaced"
USER_CREATED = "user_created"
# Authorization and abuse
AUTHZ_FAIL = "authz_fail"
AUTHZ_ADMIN = "authz_admin"
CSRF_FAIL = "authz_csrf_fail"
ORIGIN_REJECTED = "malicious_cors"
PROXY_REJECTED = "malicious_direct_access"
RATE_LIMIT = "excess_rate_limit_exceeded"
UPLOAD_REJECTED = "upload_validation"
WEBHOOK_REJECTED = "webhook_rejected"

_SENSITIVE_FIELD = re.compile(
    r"password|token|secret|otp|recovery|cookie|email|code$|body", re.IGNORECASE
)
_MAX_TEXT = 120

Level = Literal["info", "warning"]


def remember_principal(request: Request, user_id: uuid.UUID, session_id: uuid.UUID) -> None:
    """Called once the request's session is known, so events raised later carry it."""
    request.state.security_user_id = user_id
    request.state.security_session_id = session_id


def _clean(value: Any) -> Any:
    if value is None or isinstance(value, bool | int | float):
        return value
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)[:_MAX_TEXT]


def security_event(
    event: str,
    request: Request | None = None,
    *,
    level: Level = "info",
    user_id: uuid.UUID | None = None,
    session_id: uuid.UUID | None = None,
    **detail: Any,
) -> None:
    """Log and count one security event.

    The account and session default to the ones the request was authenticated with; pass them
    explicitly when the event creates or names another (a sign-in, an account just created).
    """
    ip = None
    if request is not None:
        user_id = user_id or getattr(request.state, "security_user_id", None)
        session_id = session_id or getattr(request.state, "security_session_id", None)
        ip = client_ip(request)
    fields = {
        key: _clean(value) for key, value in detail.items() if not _SENSITIVE_FIELD.search(key)
    }
    request_id = structlog.contextvars.get_contextvars().get("request_id")
    collector.count_event(event)
    getattr(log, level)(
        event,
        security=True,
        user_id=_clean(user_id),
        session_id=_clean(session_id),
        ip=ip,
        request_id=request_id,
        **fields,
    )
