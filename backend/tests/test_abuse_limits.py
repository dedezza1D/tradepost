"""Limits on sensitive flows: IPv6 grouped per /64, a second key per account, smaller quotas
for new accounts, caps on open checkouts and a pause after repeated card declines."""

import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from tests.conftest import create_listing, make_client, register
from tests.test_checkout import checkout, pay, signed_in_client, sql
from tradepost.config import get_settings
from tradepost.security.client import network_key
from tradepost.security.limits import (
    MAX_CARD_DECLINES,
    MAX_OPEN_CHECKOUTS,
    MAX_OPEN_CHECKOUTS_PER_LISTING,
)

CARD = {"payment_method_id": "master", "installments": 1, "payer_email": "b@example.com"}


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Freeze the limiter at the start of a UTC day, which also starts every shorter window, so
    no count straddles two fixed windows."""
    from tradepost.security import ratelimit

    frozen = float(int(time.time()) // 86400 * 86400 + 1)
    monkeypatch.setattr(ratelimit, "time", SimpleNamespace(time=lambda: frozen))


@pytest.fixture
def forwarded_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the client address from a header, as behind the production proxy."""
    monkeypatch.setattr(get_settings(), "client_ip_header", "x-client-ip")


def at(address: str) -> dict[str, str]:
    return {"x-client-ip": address}


# --- client address ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
        ("2001:DB8:1:2:0:0:0:9", "2001:db8:1:2::/64"),
        ("fe80::1%eth0", "fe80::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("not an address", "invalid"),
        ("203.0.113.7:443", "invalid"),
        ("", "invalid"),
        ("unknown", "invalid"),
    ],
)
def test_network_key_groups_ipv6_per_64(address: str, key: str) -> None:
    assert network_key(address) == key


async def test_ipv6_addresses_in_one_64_share_the_quota(
    app: Any, frozen_clock: None, forwarded_ip: None
) -> None:
    # Sign-up allows 10 per address per hour.
    async with make_client(app) as client:
        for host in range(10):
            response = await client.post(
                "/api/auth/register",
                json={
                    "email": f"v6-{uuid.uuid4().hex[:8]}@example.com",
                    "password": "correct horse battery",
                    "display_name": "V6",
                    "city": "Recife",
                    "state": "PE",
                },
                headers=at(f"2001:db8:a:b::{host + 1:x}"),
            )
            assert response.status_code == 201, response.text
            client.cookies.clear()

        body = {
            "email": "x@example.com",
            "password": "correct horse battery",
            "display_name": "Xavier",
            "city": "Recife",
            "state": "PE",
        }
        same_64 = await client.post(
            "/api/auth/register", json=body, headers=at("2001:db8:a:b:dead:beef:0:1")
        )
        assert same_64.status_code == 429
        assert same_64.json()["error"]["code"] == "rate_limited"

        other_64 = await client.post("/api/auth/register", json=body, headers=at("2001:db8:a:c::1"))
        assert other_64.status_code == 201, other_64.text


# --- per account -------------------------------------------------------------------------------


async def test_the_account_limit_holds_across_addresses(
    app: Any, seller: Any, frozen_clock: None, forwarded_ip: None
) -> None:
    # Questions allow 20 per hour per address and per account.
    item = await create_listing(seller)
    asker = await signed_in_client(app, "asker")
    async with asker:
        for n in range(20):
            response = await asker.post(
                f"/api/listings/{item['id']}/questions",
                json={"body": f"Ainda disponível? Pergunta {n}"},
                headers=at(f"198.51.100.{n + 1}"),
            )
            assert response.status_code == 201, response.text
        fresh_address = at("192.0.2.200")
        limited = await asker.post(
            f"/api/listings/{item['id']}/questions",
            json={"body": "Mais uma pergunta"},
            headers=fresh_address,
        )
        assert limited.status_code == 429

    # The address itself is not limited: another account asks from it.
    other = await signed_in_client(app, "other")
    async with other:
        allowed = await other.post(
            f"/api/listings/{item['id']}/questions",
            json={"body": "Faz entrega?"},
            headers=fresh_address,
        )
        assert allowed.status_code == 201, allowed.text


# --- new accounts ------------------------------------------------------------------------------


async def test_new_accounts_start_fewer_conversations(
    app: Any, seller: Any, frozen_clock: None
) -> None:
    item = await create_listing(seller)
    buyer = await signed_in_client(app, "newcomer")
    async with buyer:
        for _ in range(10):
            response = await buyer.post("/api/conversations", json={"listing_id": item["id"]})
            assert response.status_code == 200, response.text
        limited = await buyer.post("/api/conversations", json={"listing_id": item["id"]})
        assert limited.status_code == 429

        # Past its first week, the account has only the regular hourly quota.
        await sql(app, "UPDATE users SET created_at = now() - interval '8 days'")
        allowed = await buyer.post("/api/conversations", json={"listing_id": item["id"]})
        assert allowed.status_code == 200, allowed.text


async def test_new_accounts_open_fewer_checkouts(
    app: Any, seller: Any, buyer: Any, frozen_clock: None
) -> None:
    item = await create_listing(seller, stock=5)
    for _ in range(10):
        created = await checkout(buyer, [(item["id"], 1)])
        assert created.status_code == 201, created.text
        await buyer.post(f"/api/checkouts/{created.json()['id']}/cancel")
    limited = await checkout(buyer, [(item["id"], 1)])
    assert limited.status_code == 429

    await sql(app, "UPDATE users SET created_at = now() - interval '8 days'")
    allowed = await checkout(buyer, [(item["id"], 1)])
    assert allowed.status_code == 201, allowed.text


async def test_new_accounts_publish_fewer_listings(app: Any, frozen_clock: None) -> None:
    async with make_client(app) as seller:
        await register(seller)
        for _ in range(10):
            await create_listing(seller)
        draft = await create_listing(seller, publish=False)
        photo = await seller.post(
            f"/api/listings/{draft['id']}/photos",
            files={"file": ("p.png", _png(), "image/png")},
        )
        assert photo.status_code == 201, photo.text
        limited = await seller.post(f"/api/listings/{draft['id']}/publish")
        assert limited.status_code == 429


def _png() -> bytes:
    from tests.conftest import image_bytes

    return image_bytes()


# --- stock denial ------------------------------------------------------------------------------


async def test_open_checkouts_are_capped_per_listing_and_per_account(
    app: Any, seller: Any, buyer: Any, frozen_clock: None
) -> None:
    assert (MAX_OPEN_CHECKOUTS, MAX_OPEN_CHECKOUTS_PER_LISTING) == (3, 2)
    first = await create_listing(seller, stock=5)
    second = await create_listing(seller, stock=5)
    third = await create_listing(seller, stock=5)

    key = uuid.uuid4().hex
    opened = [await checkout(buyer, [(first["id"], 1)], key=key)]
    opened.append(await checkout(buyer, [(first["id"], 1)]))
    assert [r.status_code for r in opened] == [201, 201]

    same_listing = await checkout(buyer, [(first["id"], 1)])
    assert same_listing.status_code == 409
    assert same_listing.json()["error"]["code"] == "too_many_open_checkouts_listing"

    assert (await checkout(buyer, [(second["id"], 1)])).status_code == 201
    over = await checkout(buyer, [(third["id"], 1)])
    assert over.status_code == 409
    assert over.json()["error"]["code"] == "too_many_open_checkouts"
    # The refused checkouts reserved nothing.
    stock = await sql(app, "SELECT stock FROM listings WHERE id = :id", id=third["id"])
    assert stock == [(5,)]

    # Retrying a checkout already open is not a new one.
    replay = await checkout(buyer, [(first["id"], 1)], key=key)
    assert replay.status_code == 200

    # Cancelling one, or letting it expire, frees a place.
    await buyer.post(f"/api/checkouts/{opened[0].json()['id']}/cancel")
    assert (await checkout(buyer, [(third["id"], 1)])).status_code == 201
    await sql(
        app,
        "UPDATE checkouts SET expires_at = now() - interval '1 second' WHERE id = :id",
        id=opened[1].json()["id"],
    )
    assert (await checkout(buyer, [(first["id"], 1)])).status_code == 201


# --- card testing ------------------------------------------------------------------------------


async def test_repeated_card_declines_pause_card_payments(
    app: Any, seller: Any, buyer: Any, frozen_clock: None
) -> None:
    item = await create_listing(seller)
    created = (await checkout(buyer, [(item["id"], 1)])).json()
    for _ in range(MAX_CARD_DECLINES):
        declined = await pay(buyer, created["id"], "card", token="tok_declined", **CARD)
        assert declined.status_code == 200, declined.text

    paused = await pay(buyer, created["id"], "card", token="tok_approved", **CARD)
    assert paused.status_code == 429
    assert paused.json()["error"]["code"] == "card_declines"
    assert 0 < int(paused.headers["Retry-After"]) <= 3600
    assert len(await sql(app, "SELECT id FROM payment_attempts")) == MAX_CARD_DECLINES

    # Pix is not card testing: the buyer can still pay that way.
    assert (await pay(buyer, created["id"], "pix")).status_code == 200

    # Once the declines leave the window, cards are accepted again.
    await sql(app, "UPDATE payment_attempts SET created_at = now() - interval '61 minutes'")
    approved = await pay(buyer, created["id"], "card", token="tok_approved", **CARD)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "paid"


async def test_card_declines_count_per_account(
    app: Any, seller: Any, buyer: Any, frozen_clock: None
) -> None:
    item = await create_listing(seller, stock=2)
    created = (await checkout(buyer, [(item["id"], 1)])).json()
    for _ in range(MAX_CARD_DECLINES):
        await pay(buyer, created["id"], "card", token="tok_declined", **CARD)

    # Another account is not affected by this buyer's declines.
    other = await signed_in_client(app, "other")
    async with other:
        mine = (await checkout(other, [(item["id"], 1)])).json()
        paid = await pay(other, mine["id"], "card", token="tok_approved", **CARD)
        assert paid.status_code == 200, paid.text
        assert paid.json()["status"] == "paid"
