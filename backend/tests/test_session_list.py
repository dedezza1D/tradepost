"""The account's signed-in devices: listing them and ending one or all of the others."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.conftest import ApiClient, make_client, register
from tests.test_checkout import sql
from tests.test_mfa import Clock, enable
from tradepost.identity.user_agents import describe

CHROME_WINDOWS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko)"
    " Chrome/131.0.0.0 Safari/537.36"
)
SAFARI_IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15"
    " (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1"
)
FIREFOX_LINUX = "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0"


def test_devices_are_described_by_browser_and_system() -> None:
    assert describe(CHROME_WINDOWS) == ("Chrome", "Windows")
    assert describe(SAFARI_IPHONE) == ("Safari", "iOS")
    assert describe(FIREFOX_LINUX) == ("Firefox", "Linux")
    edge_mac = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko)"
        " Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
    )
    assert describe(edge_mac) == ("Edge", "macOS")
    samsung_android = (
        "Mozilla/5.0 (Linux; Android 14; SM-S918B) AppleWebKit/537.36 (KHTML, like Gecko)"
        " SamsungBrowser/26.0 Chrome/122.0.0.0 Mobile Safari/537.36"
    )
    assert describe(samsung_android) == ("Samsung Internet", "Android")
    assert describe("curl/8.5.0") == (None, None)
    assert describe(None) == (None, None)


async def sign_in(app: Any, user: dict[str, Any], agent: str) -> ApiClient:
    browser = make_client(app)
    browser.headers["User-Agent"] = agent
    response = await browser.post(
        "/api/auth/login", json={"email": user["email"], "password": user["password"]}
    )
    assert response.status_code == 200, response.text
    return browser


async def sessions(client: Any) -> list[dict[str, Any]]:
    response = await client.get("/api/auth/sessions")
    assert response.status_code == 200, response.text
    body: list[dict[str, Any]] = response.json()
    return body


async def test_lists_the_devices_signed_in_without_secrets(app: Any) -> None:
    async with make_client(app) as laptop:
        laptop.headers["User-Agent"] = CHROME_WINDOWS
        user = await register(laptop)
        phone = await sign_in(app, user, SAFARI_IPHONE)
        old = await sign_in(app, user, FIREFOX_LINUX)
        ended = await sign_in(app, user, FIREFOX_LINUX)
        await ended.post("/api/auth/logout")
        # Left unused past the idle limit: no longer a signed-in device.
        old_token = old.cookies["tp_session"]
        await sql(
            app,
            "UPDATE sessions SET last_seen_at = :seen WHERE user_agent = :agent"
            " AND revoked_at IS NULL",
            seen=datetime.now(UTC) - timedelta(days=8),
            agent=FIREFOX_LINUX,
        )

        response = await laptop.get("/api/auth/sessions")
        listed = response.json()
        assert [(s["browser"], s["os"], s["current"]) for s in listed] == [
            ("Chrome", "Windows", True),
            ("Safari", "iOS", False),
        ]
        assert set(listed[0]) == {
            "id",
            "browser",
            "os",
            "created_at",
            "last_seen_at",
            "current",
            "second_factor",
        }
        assert not any(s["second_factor"] for s in listed)
        for secret in (
            laptop.cookies["tp_session"],
            laptop.cookies["tp_csrf"],
            phone.cookies["tp_session"],
            phone.cookies["tp_csrf"],
            old_token,
        ):
            assert secret not in response.text
        # Each device sees itself as the current one.
        assert [s["current"] for s in await sessions(phone)] == [True, False]
        for browser in (phone, old, ended):
            await browser.aclose()


async def test_sessions_owing_the_second_factor_are_not_listed(
    client: Any, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch)
    user = await register(client)
    await enable(client, user["password"], clock)
    async with make_client(app) as other:
        response = await other.post(
            "/api/auth/login", json={"email": user["email"], "password": user["password"]}
        )
        assert response.json() == {"mfa_required": True}
        # Halfway through signing in, the other browser cannot see the list either.
        assert (await other.get("/api/auth/sessions")).status_code == 401
    [only] = await sessions(client)
    assert only["current"] is True
    assert only["second_factor"] is True


async def test_ending_a_device_signs_it_out_at_once(client: Any, app: Any) -> None:
    user = await register(client)
    phone = await sign_in(app, user, SAFARI_IPHONE)
    assert (await phone.get("/api/auth/me")).status_code == 200
    [_, other] = await sessions(client)
    response = await client.delete(f"/api/auth/sessions/{other['id']}")
    assert response.status_code == 204
    assert (await phone.get("/api/auth/me")).status_code == 401
    assert (await phone.get("/api/auth/sessions")).status_code == 401
    await phone.aclose()
    assert [s["current"] for s in await sessions(client)] == [True]
    # Already ended: nothing left to end.
    assert (await client.delete(f"/api/auth/sessions/{other['id']}")).status_code == 404


async def test_another_accounts_session_looks_missing(client: Any, app: Any) -> None:
    await register(client)
    async with make_client(app) as stranger:
        await register(stranger)
        [theirs] = await sessions(stranger)
        response = await client.delete(f"/api/auth/sessions/{theirs['id']}")
        missing = await client.delete(f"/api/auth/sessions/{uuid.uuid4()}")
        assert response.status_code == missing.status_code == 404
        assert response.json() == missing.json()
        assert (await stranger.get("/api/auth/me")).status_code == 200


async def test_ending_this_device_signs_out(client: Any) -> None:
    await register(client)
    token = client.cookies["tp_session"]
    [this] = await sessions(client)
    response = await client.delete(f"/api/auth/sessions/{this['id']}")
    assert response.status_code == 204
    cleared = [c.split("=", 1)[0] for c in response.headers.get_list("set-cookie")]
    assert "tp_session" in cleared
    # The token itself no longer works, cookie or not.
    me = await client.get("/api/auth/me", headers={"Cookie": f"tp_session={token}"})
    assert me.status_code == 401


async def test_sign_out_of_every_other_device(
    client: Any, app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock(monkeypatch)
    user = await register(client)
    secret, _ = await enable(client, user["password"], clock)
    credentials = {"email": user["email"], "password": user["password"]}
    async with make_client(app) as phone, make_client(app) as tablet, make_client(app) as halfway:
        for browser in (phone, tablet):
            await browser.post("/api/auth/login", json=credentials)
            second = await browser.post("/api/auth/login/mfa", json={"code": clock.code(secret)})
            assert second.status_code == 200, second.text
        # Password given, code still owed.
        await halfway.post("/api/auth/login", json=credentials)
        assert len(await sessions(client)) == 3

        response = await client.post("/api/auth/sessions/sign-out-others")
        assert response.status_code == 204
        for browser in (phone, tablet):
            assert (await browser.get("/api/auth/me")).status_code == 401
        finish = await halfway.post("/api/auth/login/mfa", json={"code": clock.code(secret)})
        assert finish.status_code == 401
    assert (await client.get("/api/auth/me")).status_code == 200
    assert [s["current"] for s in await sessions(client)] == [True]


async def test_ending_sessions_needs_the_csrf_token(client: Any) -> None:
    await register(client)
    [this] = await sessions(client)
    response = await client.delete(
        f"/api/auth/sessions/{this['id']}", headers={"X-CSRF-Token": "wrong"}
    )
    assert response.status_code == 403
    response = await client.post(
        "/api/auth/sessions/sign-out-others", headers={"X-CSRF-Token": "wrong"}
    )
    assert response.status_code == 403
    assert (await client.get("/api/auth/me")).status_code == 200
