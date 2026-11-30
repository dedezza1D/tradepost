"""Security events in the log, their per-minute counts and the alert rules built on them, and
the administrators' audit trail."""

import uuid
from typing import Any

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.exc import DBAPIError

from tests.conftest import create_listing, make_client, register
from tests.test_checkout import sql
from tests.test_mfa import Clock, enable
from tests.test_ops import admin_client, flush_now
from tradepost.config import get_settings
from tradepost.identity import router as identity_router
from tradepost.ops.metrics import collector
from tradepost.ops.service import SECURITY_SPIKES, evaluate
from tradepost.security import events


class SecurityLog:
    """Stands in for the security logger and keeps what it was given."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.entries.append(("info", event, fields))

    def warning(self, event: str, **fields: Any) -> None:
        self.entries.append(("warning", event, fields))

    def names(self) -> list[str]:
        return [event for _, event, _ in self.entries]

    def of(self, name: str) -> list[dict[str, Any]]:
        return [fields for _, event, fields in self.entries if event == name]

    def text(self) -> str:
        return repr(self.entries)


@pytest.fixture
def security_log(monkeypatch: pytest.MonkeyPatch) -> SecurityLog:
    recorder = SecurityLog()
    monkeypatch.setattr(events, "log", recorder)
    return recorder


async def _session_ids(app: Any, email: str) -> list[uuid.UUID]:
    rows = await sql(
        app,
        "SELECT s.id FROM sessions s JOIN users u ON u.id = s.user_id WHERE u.email = :e"
        " ORDER BY s.created_at",
        e=email,
    )
    return [row[0] for row in rows]


async def test_sign_in_events_name_the_account_and_never_the_secrets(
    app: Any, security_log: SecurityLog
) -> None:
    async with make_client(app) as browser:
        user = await register(browser)
        user_id = user["id"]
        [created] = security_log.of(events.USER_CREATED)
        assert created["user_id"] == user_id
        assert created["session_id"] == str((await _session_ids(app, user["email"]))[0])
        await browser.post("/api/auth/logout")
        assert security_log.of(events.LOGOUT)[0]["user_id"] == user_id

        wrong = await browser.post(
            "/api/auth/login", json={"email": user["email"], "password": "not my password"}
        )
        unknown = await browser.post(
            "/api/auth/login",
            json={"email": "nobody@example.com", "password": "nobody's password"},
        )
        ok = await browser.post(
            "/api/auth/login", json={"email": user["email"], "password": user["password"]}
        )
        assert (wrong.status_code, unknown.status_code, ok.status_code) == (401, 401, 200)
        token = browser.cookies.get("tp_session")

    failures = security_log.of(events.LOGIN_FAIL)
    assert [(f["user_id"], f["known_account"]) for f in failures] == [
        (user_id, True),
        (None, False),
    ]
    [success] = security_log.of(events.LOGIN_SUCCESS)
    assert success["user_id"] == user_id
    assert success["session_id"] == str((await _session_ids(app, user["email"]))[-1])
    assert success["request_id"] == ok.headers["x-request-id"]
    assert success["ip"]
    assert success["security"] is True
    levels = {event: level for level, event, _ in security_log.entries}
    assert levels[events.LOGIN_FAIL] == "warning"
    assert levels[events.LOGIN_SUCCESS] == "info"
    # Neither what was typed nor what the server handed back.
    text = security_log.text()
    for secret in (user["password"], "not my password", "nobody's password", token):
        assert secret
        assert secret not in text
    for address in (user["email"], "nobody@example.com"):
        assert address not in text


async def test_repeated_failures_lock_the_account_and_say_so(
    app: Any, security_log: SecurityLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(identity_router, "LOGIN_FAILURES", 2)
    async with make_client(app) as browser:
        user = await register(browser)
    async with make_client(app) as attacker:
        statuses = [
            (
                await attacker.post(
                    "/api/auth/login", json={"email": user["email"], "password": "guess number"}
                )
            ).status_code
            for _ in range(3)
        ]
    assert statuses == [401, 401, 429]
    [lock] = security_log.of(events.LOGIN_LOCK)
    assert lock["user_id"] == user["id"]
    [limited] = security_log.of(events.RATE_LIMIT)
    assert limited["path"] == "/api/auth/login"
    assert limited["reason"] == "rate_limited"


async def test_second_factor_events(
    client: Any, app: Any, security_log: SecurityLog, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch)
    user = await register(client)
    secret, codes = await enable(client, user["password"], clock)
    [enabled] = security_log.of(events.MFA_ENABLED)
    # The session that replaced the one used to turn it on.
    assert enabled["session_id"] == str((await _session_ids(app, user["email"]))[-1])

    async with make_client(app) as browser:
        credentials = {"email": user["email"], "password": user["password"]}
        assert (await browser.post("/api/auth/login", json=credentials)).json() == {
            "mfa_required": True
        }
        wrong = await browser.post("/api/auth/login/mfa", json={"code": "000000"})
        assert wrong.status_code == 400
        right = await browser.post("/api/auth/login/mfa", json={"recovery_code": codes[0]})
        assert right.status_code == 200
    [failed] = security_log.of(events.MFA_FAIL)
    assert (failed["user_id"], failed["method"]) == (user["id"], "totp")
    [signed_in] = security_log.of(events.LOGIN_SUCCESS)
    assert signed_in["method"] == "recovery_code"

    regenerated = await client.post(
        "/api/auth/mfa/recovery-codes", json={"password": user["password"]}
    )
    assert regenerated.status_code == 200
    off = await client.post(
        "/api/auth/mfa/disable", json={"password": user["password"], "code": clock.code(secret)}
    )
    assert off.status_code == 204
    assert security_log.of(events.MFA_RECOVERY_CODES)[0]["user_id"] == user["id"]
    assert security_log.of(events.MFA_DISABLED)[0]["user_id"] == user["id"]
    text = security_log.text()
    for secret_value in (*codes, regenerated.json()["recovery_codes"][0], user["password"]):
        assert secret_value not in text


async def test_password_events(client: Any, app: Any, security_log: SecurityLog) -> None:
    user = await register(client)
    new_password = "another long passphrase"
    wrong = await client.post(
        "/api/auth/password",
        json={"current_password": "not the password", "new_password": new_password},
    )
    changed = await client.post(
        "/api/auth/password",
        json={"current_password": user["password"], "new_password": new_password},
    )
    assert (wrong.status_code, changed.status_code) == (401, 204)
    async with make_client(app) as anonymous:
        forged = await anonymous.post(
            "/api/auth/password-reset/confirm",
            json={"token": "forged-token-value-0123456789", "new_password": new_password},
        )
    assert forged.status_code == 400
    assert security_log.of(events.PASSWORD_CHANGE_FAIL)[0]["user_id"] == user["id"]
    assert security_log.of(events.PASSWORD_CHANGE)[0]["method"] == "change"
    assert security_log.of(events.PASSWORD_RESET_FAIL)[0]["user_id"] is None
    text = security_log.text()
    for secret in (new_password, "forged-token-value-0123456789"):
        assert secret not in text


async def test_refused_requests_are_security_events(
    client: Any, app: Any, security_log: SecurityLog
) -> None:
    user = await register(client)
    csrf = await client.patch(
        "/api/auth/me", json={"display_name": "New"}, headers={"X-CSRF-Token": "forged"}
    )
    origin = await client.patch(
        "/api/auth/me", json={"display_name": "New"}, headers={"Origin": "https://evil.example"}
    )
    admin_only = await client.get("/api/admin/ops")
    assert (csrf.status_code, origin.status_code, admin_only.status_code) == (403, 403, 403)
    [csrf_event] = security_log.of(events.CSRF_FAIL)
    assert (csrf_event["user_id"], csrf_event["path"]) == (user["id"], "/api/auth/me")
    [origin_event] = security_log.of(events.ORIGIN_REJECTED)
    assert origin_event["origin"] == "https://evil.example"
    [denied] = security_log.of(events.AUTHZ_FAIL)
    assert (denied["user_id"], denied["path"], denied["reason"]) == (
        user["id"],
        "/api/admin/ops",
        "forbidden",
    )
    assert "forged" not in security_log.text()


async def test_requests_that_skip_the_proxy_are_security_events(
    security_log: SecurityLog, migrated: None
) -> None:
    from tradepost.main import create_app

    settings = get_settings().model_copy(update={"proxy_secret": SecretStr("shared-secret")})
    application = create_app(settings)  # refused before any route: no lifespan needed
    transport = httpx.ASGITransport(app=application)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as direct:
        refused = await direct.get("/api/categories", headers={"x-proxy-secret": "guessed"})
    assert refused.status_code == 403
    [event] = security_log.of(events.PROXY_REJECTED)
    assert (event["path"], event["header_sent"]) == ("/api/categories", True)
    assert "guessed" not in security_log.text()


async def test_rejected_uploads_and_webhooks_are_security_events(
    app: Any, seller: Any, security_log: SecurityLog
) -> None:
    listing = await create_listing(seller, publish=False)
    upload = await seller.post(
        f"/api/listings/{listing['id']}/photos",
        files={"file": ("p.png", b"not an image at all", "image/png")},
    )
    assert upload.status_code == 400
    [rejected] = security_log.of(events.UPLOAD_REJECTED)
    assert rejected["reason"] == "invalid_image"
    assert rejected["path"] == "/api/listings/{id}/photos"
    async with make_client(app) as provider:
        webhook = await provider.post(
            "/api/webhooks/fake",
            content=b'{"id": "x", "type": "t", "payment": "fake_1"}',
            headers={"x-fake-signature": "forged"},
        )
    assert webhook.status_code == 400
    [forged] = security_log.of(events.WEBHOOK_REJECTED)
    assert forged["path"] == "/api/webhooks/fake"


def test_fields_that_could_hold_secrets_are_dropped(security_log: SecurityLog) -> None:
    events.security_event(
        "test_event",
        password="p4ss",
        recovery_code="r3c",
        session_token="t0k",
        email="someone@example.com",
        note="x" * 500,
        kind="kept",
    )
    [(_, _, fields)] = security_log.entries
    for secret in ("p4ss", "r3c", "t0k", "someone@example.com"):
        assert secret not in repr(fields)
    assert fields["kind"] == "kept"
    assert len(fields["note"]) == 120


# --- counts and alerts -------------------------------------------------------------------------


async def test_events_are_counted_per_minute(client: Any, app: Any) -> None:
    collector.drain_events()
    for _ in range(3):
        await client.post("/api/auth/login", json={"email": "x@example.com", "password": "nope"})
    await flush_now(app)
    rows = await sql(app, "SELECT event, count FROM security_event_stats")
    assert (events.LOGIN_FAIL, 3) in rows


@pytest.mark.parametrize(("key", "names", "threshold", "severity"), SECURITY_SPIKES)
async def test_spikes_of_security_events_raise_alerts(
    app: Any, key: str, names: tuple[str, ...], threshold: int, severity: str
) -> None:
    async def firing() -> dict[str, str]:
        async with app.state.db.sessionmaker() as db:
            return {a.key: a.severity for a in await evaluate(db, get_settings())}

    # Just under the threshold, spread over the event names and two minutes: no alert.
    first, *rest = names
    await sql(
        app,
        "INSERT INTO security_event_stats VALUES"
        " (date_trunc('minute', now()) - interval '1 minute', :e, :n)",
        e=first,
        n=threshold - 1 - len(rest),
    )
    for name in rest:
        await sql(
            app,
            "INSERT INTO security_event_stats VALUES (date_trunc('minute', now()), :e, 1)",
            e=name,
        )
    assert key not in await firing()
    await sql(
        app,
        "INSERT INTO security_event_stats VALUES (date_trunc('minute', now()), :e, 1)"
        " ON CONFLICT (minute, event) DO UPDATE SET count = security_event_stats.count + 1",
        e=first,
    )
    assert (await firing())[key] == severity
    # Older events no longer count.
    await sql(app, "UPDATE security_event_stats SET minute = minute - interval '1 hour'")
    assert key not in await firing()


# --- audit trail -------------------------------------------------------------------------------


async def test_the_audit_trail_only_takes_inserts(app: Any) -> None:
    admin = await admin_client(app)
    try:
        flipped = await admin.put("/api/admin/flags/ai", json={"enabled": False})
        assert flipped.status_code == 200
    finally:
        await admin.aclose()
    [(action, outcome, detail)] = await sql(app, "SELECT action, outcome, detail FROM audit_events")
    assert (action, outcome, detail) == ("flag.set", "off", {"before": True})
    for statement in ("UPDATE audit_events SET outcome = 'on'", "DELETE FROM audit_events"):
        with pytest.raises(DBAPIError, match="append-only"):
            await sql(app, statement)
    assert len(await sql(app, "SELECT id FROM audit_events")) == 1
