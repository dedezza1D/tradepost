"""Checkout and order rules: stock reservation, payment application, expiry, refunds.

Invariants this module keeps:

* Stock never goes negative and is never sold twice: reserving is one conditional UPDATE per
  listing (``stock >= q``), inside the transaction that creates the checkout.
* A checkout is paid at most once. Payment results are applied under a row lock on the
  checkout; a second successful attempt (double payment) or a payment that arrives after the
  reservation expired is refunded automatically.
* Applying the same payment result twice changes nothing (webhook redelivery, reconciliation
  racing a webhook). Ledger rows are unique per (order, kind).
"""

import hashlib
import json
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from tradepost.catalog.models import (
    Listing,
    ListingPhoto,
    ListingStatus,
    ListingVariant,
    ShippingMode,
)
from tradepost.config import Settings
from tradepost.coupons import discount_for, find_usable, release_use, reserve_use
from tradepost.errors import AppError, Conflict, Forbidden, NotFound, TooManyRequests
from tradepost.geo.models import Municipality
from tradepost.identity.models import User
from tradepost.logs import get_logger
from tradepost.notifications.service import notify
from tradepost.orders.models import (
    AttemptStatus,
    CartItem,
    Checkout,
    CheckoutStatus,
    LedgerEntry,
    LedgerKind,
    Order,
    OrderEvent,
    OrderItem,
    OrderStatus,
    PaymentAttempt,
    StockReservation,
)
from tradepost.payments.base import (
    CardData,
    CheckoutRef,
    Method,
    PaymentRegistry,
    StatusResult,
)
from tradepost.security.limits import (
    CARD_DECLINE_WINDOW,
    MAX_CARD_DECLINES,
    MAX_OPEN_CHECKOUTS,
    MAX_OPEN_CHECKOUTS_PER_LISTING,
)
from tradepost.shipping import SERVICES, Parcel, Service, distance_km, quoter
from tradepost.social.blocks import is_blocked
from tradepost.social.service import alert_low_stock

log = get_logger(__name__)

MAX_LINES = 20


def order_summary(order: Order) -> dict[str, object]:
    """Language-neutral facts a notification about an order needs."""
    items = list(order.items)
    return {
        "order_id": str(order.id),
        "title": items[0].title if items else "",
        "more_items": max(len(items) - 1, 0),
        "total_cents": order.total_cents,
    }


EXPIRY_GRACE = timedelta(minutes=10)
MAX_QUANTITY = 10
NO_VARIANT = uuid.UUID(int=0)


@dataclass(frozen=True)
class Line:
    listing_id: uuid.UUID
    quantity: int
    variant_id: uuid.UUID | None = None


class OutOfStock(Conflict):
    code = "out_of_stock"


def _now() -> datetime:
    return datetime.now(UTC)


def platform_fee(items_cents: int, bps: int) -> int:
    """Commission on the items only; shipping goes entirely to the seller. Rounded down."""
    return items_cents * bps // 10_000


# --- cart ---------------------------------------------------------------------------------


async def set_cart_item(
    db: AsyncSession,
    user: User,
    listing_id: uuid.UUID,
    quantity: int,
    variant_id: uuid.UUID | None = None,
) -> None:
    key = variant_id or NO_VARIANT
    if quantity <= 0:
        await db.execute(
            delete(CartItem).where(
                CartItem.user_id == user.id,
                CartItem.listing_id == listing_id,
                CartItem.variant_id == key,
            )
        )
        return
    await _check_variant(db, Line(listing_id, quantity, variant_id))
    owner = (
        await db.execute(text("SELECT seller_id FROM listings WHERE id = :id"), {"id": listing_id})
    ).scalar_one_or_none()
    if owner is None:
        raise NotFound("Listing not found.")
    if owner == user.id:
        raise AppError("You cannot buy your own listing.", code="own_listing")
    count = (
        await db.execute(
            text(
                "SELECT count(*) FROM cart_items WHERE user_id = :u"
                " AND (listing_id, variant_id) <> (:l, :v)"
            ),
            {"u": user.id, "l": listing_id, "v": key},
        )
    ).scalar_one()
    if count >= MAX_LINES:
        raise AppError(f"A cart holds at most {MAX_LINES} items.", code="cart_full")
    stmt = insert(CartItem).values(
        user_id=user.id, listing_id=listing_id, variant_id=key, quantity=quantity
    )
    await db.execute(
        stmt.on_conflict_do_update(
            index_elements=[CartItem.user_id, CartItem.listing_id, CartItem.variant_id],
            set_={"quantity": quantity},
        )
    )


# --- checkout -----------------------------------------------------------------------------


@dataclass(frozen=True)
class AgreedPrice:
    """An accepted offer: one listing, a fixed quantity, a unit price agreed in the chat."""

    offer_id: uuid.UUID
    listing_id: uuid.UUID
    quantity: int
    unit_price_cents: int
    variant_id: uuid.UUID | None = None


def _request_hash(
    provider: str,
    lines: list[Line],
    offer_id: uuid.UUID | None = None,
    ship_to: int | None = None,
    service: str = "standard",
    coupon_code: str | None = None,
) -> str:
    payload = json.dumps(
        {
            "p": provider,
            "l": [[str(x.listing_id), str(x.variant_id or ""), x.quantity] for x in lines],
            "o": str(offer_id) if offer_id else None,
            "d": [ship_to, service, coupon_code.upper() if coupon_code else None],
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def _normalize(lines: list[Line]) -> list[Line]:
    merged: dict[tuple[uuid.UUID, uuid.UUID | None], int] = defaultdict(int)
    for line in lines:
        merged[(line.listing_id, line.variant_id)] += line.quantity
    if not merged:
        raise AppError("Nothing to buy.", code="empty_checkout")
    if len(merged) > MAX_LINES:
        raise AppError(f"At most {MAX_LINES} different items per checkout.", code="too_many_items")
    if any(q < 1 or q > MAX_QUANTITY for q in merged.values()):
        raise AppError(f"Quantity must be between 1 and {MAX_QUANTITY}.", code="bad_quantity")
    # A fixed lock order (by listing id, then option) keeps concurrent checkouts from deadlocking.
    keys = sorted(merged, key=lambda k: (k[0], k[1] or uuid.UUID(int=0)))
    return [Line(lid, merged[(lid, vid)], vid) for lid, vid in keys]


_RESERVE = text(
    """
    UPDATE listings
       SET stock = stock - :q,
           version = version + 1,
           updated_at = now(),
           status = CASE WHEN stock - :q = 0 THEN 'sold_out'::listing_status ELSE status END
     WHERE id = :id AND status = 'active' AND stock >= :q AND seller_id <> :buyer
       AND NOT EXISTS (
           SELECT 1 FROM blocks
            WHERE (blocker_id = listings.seller_id AND blocked_id = :buyer)
               OR (blocker_id = :buyer AND blocked_id = listings.seller_id))
    RETURNING seller_id, title, stock
    """
)

_RESERVE_VARIANT = text(
    """
    UPDATE listing_variants SET stock = stock - :q
     WHERE id = :v AND listing_id = :id AND active AND stock >= :q
    RETURNING name, stock
    """
)

_RELEASE = text(
    """
    UPDATE listings
       SET stock = stock + :q,
           version = version + 1,
           updated_at = now(),
           status = CASE WHEN status = 'sold_out' THEN 'active'::listing_status ELSE status END
     WHERE id = :id
    """
)

_RELEASE_VARIANT = text("UPDATE listing_variants SET stock = stock + :q WHERE id = :v")


async def release_stock(
    db: AsyncSession, listing_id: uuid.UUID, variant_id: uuid.UUID | None, quantity: int
) -> None:
    if variant_id is not None:
        await db.execute(_RELEASE_VARIANT, {"v": variant_id, "q": quantity})
    await db.execute(_RELEASE, {"id": listing_id, "q": quantity})


async def _explain_unavailable(db: AsyncSession, listing_id: uuid.UUID, buyer: User) -> AppError:
    row = (
        await db.execute(
            text("SELECT seller_id, status, stock FROM listings WHERE id = :id"),
            {"id": listing_id},
        )
    ).one_or_none()
    if row is None:
        return NotFound("Listing not found.", listing_id=str(listing_id))
    if row.seller_id == buyer.id:
        return AppError("You cannot buy your own listing.", code="own_listing")
    if await is_blocked(db, buyer.id, row.seller_id):
        return NotFound("Listing not found.", listing_id=str(listing_id))
    return OutOfStock(
        "Not enough stock for one of the items.",
        listing_id=str(listing_id),
        available=row.stock if row.status == "active" else 0,
    )


async def active_variants(
    db: AsyncSession, listing_id: uuid.UUID
) -> dict[uuid.UUID, ListingVariant]:
    rows = await db.execute(
        select(ListingVariant).where(
            ListingVariant.listing_id == listing_id, ListingVariant.active.is_(True)
        )
    )
    return {v.id: v for v in rows.scalars()}


async def _check_variant(db: AsyncSession, line: Line) -> ListingVariant | None:
    """A listing with variants needs one chosen; one without must not get one."""
    variants = await active_variants(db, line.listing_id)
    if not variants:
        if line.variant_id is not None:
            raise AppError("This listing has no options.", code="unknown_variant")
        return None
    if line.variant_id is None:
        raise AppError("Choose an option (size, color…) first.", code="variant_required")
    variant = variants.get(line.variant_id)
    if variant is None:
        raise AppError("That option is no longer available.", code="unknown_variant")
    return variant


# --- pricing ---------------------------------------------------------------------------------


@dataclass
class PricedLine:
    line: Line
    listing: Listing
    variant_name: str | None
    unit_price_cents: int
    shipping_cents: int
    shipping_days: int | None


@dataclass
class SellerDraft:
    seller_id: uuid.UUID
    lines: list[PricedLine]
    shipping_service: str | None
    shipping_days: int | None
    discount_cents: int = 0
    coupon_id: uuid.UUID | None = None

    @property
    def items_cents(self) -> int:
        return sum(p.unit_price_cents * p.line.quantity for p in self.lines)

    @property
    def shipping_cents(self) -> int:
        return sum(p.shipping_cents for p in self.lines)

    @property
    def total_cents(self) -> int:
        return self.items_cents + self.shipping_cents - self.discount_cents


@dataclass
class Pricing:
    drafts: list[SellerDraft]
    destination: Municipality | None
    # Shipping of the whole checkout under each service, for the service picker.
    shipping_by_service: dict[str, int]

    @property
    def total_cents(self) -> int:
        return sum(d.total_cents for d in self.drafts)


async def _destination(
    db: AsyncSession, buyer: User, ship_to: int | None, needed: bool
) -> Municipality | None:
    code = ship_to or buyer.municipality_id
    if code is None:
        if needed:
            raise AppError("Choose where to ship to.", code="destination_required")
        return None
    city = await db.get(Municipality, code)
    if city is None:
        raise AppError("Unknown city.", code="unknown_city")
    return city


def _line_shipping(
    listing: Listing,
    quantity: int,
    dest: Municipality | None,
    origin: Municipality | None,
    service: Service,
) -> tuple[int, int | None]:
    if listing.shipping_mode != ShippingMode.CALCULATED:
        return listing.shipping_cents, None
    assert dest is not None
    if origin is None or listing.weight_grams is None:
        raise AppError("This listing cannot be shipped right now.", code="shipping_unavailable")
    parcel = Parcel(
        listing.weight_grams, listing.length_cm or 1, listing.width_cm or 1, listing.height_cm or 1
    )
    km = distance_km(origin.lat, origin.lng, dest.lat, dest.lng)
    quote = next(q for q in quoter.quote(km, parcel, quantity) if q.service == service)
    return quote.price_cents, quote.days


async def price_lines(
    db: AsyncSession,
    buyer: User,
    items: list[tuple[Line, Listing, str | None]],
    *,
    ship_to: int | None,
    service: Service,
    agreed: AgreedPrice | None,
    coupon_code: str | None = None,
) -> Pricing:
    """Prices, shipping and totals per seller. Used to quote and, after the stock is reserved,
    to create the orders: the buyer sees exactly what will be charged."""
    calculated = any(listing.shipping_mode == ShippingMode.CALCULATED for _, listing, _ in items)
    dest = await _destination(db, buyer, ship_to, calculated)
    origins: dict[int, Municipality | None] = {}
    for _, listing, _ in items:
        if listing.municipality_id is not None and listing.municipality_id not in origins:
            origins[listing.municipality_id] = await db.get(Municipality, listing.municipality_id)

    def build(svc: Service) -> list[SellerDraft]:
        drafts: dict[uuid.UUID, SellerDraft] = {}
        for line, listing, variant_name in items:
            origin = origins.get(listing.municipality_id) if listing.municipality_id else None
            shipping, days = _line_shipping(listing, line.quantity, dest, origin, svc)
            unit = (
                agreed.unit_price_cents
                if agreed is not None and line.listing_id == agreed.listing_id
                else listing.price_cents
            )
            draft = drafts.setdefault(
                listing.seller_id, SellerDraft(listing.seller_id, [], None, None)
            )
            draft.lines.append(PricedLine(line, listing, variant_name, unit, shipping, days))
            if days is not None:
                draft.shipping_service = svc
                draft.shipping_days = max(draft.shipping_days or 0, days)
        return list(drafts.values())

    by_service: dict[str, int] = {
        svc: sum(d.shipping_cents for d in build(svc)) for svc in (SERVICES if calculated else ())
    }
    drafts = build(service)
    if coupon_code:
        if agreed is not None:
            raise AppError("Coupons do not apply to an agreed offer.", code="coupon_not_with_offer")
        coupon = await find_usable(db, coupon_code, {d.seller_id for d in drafts}, buyer.id)
        draft = next(d for d in drafts if d.seller_id == coupon.seller_id)
        if draft.items_cents < coupon.min_items_cents:
            raise AppError(
                "This coupon needs a larger purchase from this seller.",
                code="coupon_min",
                min_items_cents=coupon.min_items_cents,
            )
        draft.discount_cents = discount_for(coupon, draft.items_cents, draft.shipping_cents)
        draft.coupon_id = coupon.id
    return Pricing(drafts=drafts, destination=dest, shipping_by_service=by_service)


async def quote_checkout(
    db: AsyncSession,
    buyer: User,
    lines: list[Line],
    *,
    ship_to: int | None,
    service: Service,
    agreed: AgreedPrice | None = None,
    coupon_code: str | None = None,
) -> Pricing:
    """What a checkout would cost, without reserving anything."""
    if agreed is not None:
        lines = [Line(agreed.listing_id, agreed.quantity, agreed.variant_id)]
    lines = _normalize(lines)
    items: list[tuple[Line, Listing, str | None]] = []
    for line in lines:
        listing = await db.get(Listing, line.listing_id)
        if listing is None or listing.status != ListingStatus.ACTIVE:
            raise await _explain_unavailable(db, line.listing_id, buyer)
        if listing.seller_id == buyer.id or await is_blocked(db, buyer.id, listing.seller_id):
            raise await _explain_unavailable(db, line.listing_id, buyer)
        variant = await _check_variant(db, line)
        available = variant.stock if variant else listing.stock
        if available < line.quantity:
            raise OutOfStock(
                "Not enough stock for one of the items.",
                listing_id=str(line.listing_id),
                available=available,
            )
        items.append((line, listing, variant.name if variant else None))
    return await price_lines(
        db, buyer, items, ship_to=ship_to, service=service, agreed=agreed, coupon_code=coupon_code
    )


async def create_checkout(
    db: AsyncSession,
    settings: Settings,
    registry: PaymentRegistry,
    buyer: User,
    provider: str,
    lines: list[Line],
    idempotency_key: str,
    agreed: AgreedPrice | None = None,
    *,
    ship_to: int | None = None,
    service: Service = "standard",
    coupon_code: str | None = None,
) -> tuple[Checkout, bool]:
    """Reserve stock and open a checkout. Returns (checkout, created).

    With ``agreed``, the checkout pays an accepted offer: exactly that listing, option and
    quantity, at the agreed unit price instead of the listed one."""
    registry.get(provider)
    if agreed is not None:
        lines = [Line(agreed.listing_id, agreed.quantity, agreed.variant_id)]
    lines = _normalize(lines)
    request_hash = _request_hash(
        provider, lines, agreed.offer_id if agreed else None, ship_to, service, coupon_code
    )

    existing = (
        await db.execute(
            select(Checkout).where(
                Checkout.buyer_id == buyer.id, Checkout.idempotency_key == idempotency_key
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.request_hash != request_hash:
            raise AppError(
                "This Idempotency-Key was already used for a different checkout.",
                code="idempotency_mismatch",
            )
        return existing, False

    await _check_open_checkouts(db, buyer, lines)
    # Reserve in a fixed order (listing, then option): concurrent checkouts never deadlock.
    items: list[tuple[Line, Listing, str | None]] = []
    for line in lines:
        variant_name: str | None = None
        if await _check_variant(db, line) is not None:
            taken = (
                await db.execute(
                    _RESERVE_VARIANT,
                    {"v": line.variant_id, "id": line.listing_id, "q": line.quantity},
                )
            ).one_or_none()
            if taken is None:
                raise OutOfStock(
                    "Not enough stock for this option.", listing_id=str(line.listing_id)
                )
            variant_name = taken.name
        row = (
            await db.execute(
                _RESERVE, {"id": line.listing_id, "q": line.quantity, "buyer": buyer.id}
            )
        ).one_or_none()
        if row is None:
            # The request transaction rolls back, releasing whatever was reserved before.
            raise await _explain_unavailable(db, line.listing_id, buyer)
        if row.stock == 1:
            await alert_low_stock(db, line.listing_id, row.title, exclude=buyer.id)
        listing = await db.get(Listing, line.listing_id)
        assert listing is not None
        items.append((line, listing, variant_name))

    pricing = await price_lines(
        db, buyer, items, ship_to=ship_to, service=service, agreed=agreed, coupon_code=coupon_code
    )
    for draft in pricing.drafts:
        if draft.coupon_id is not None:
            await reserve_use(db, draft.coupon_id)
    checkout = Checkout(
        id=uuid.uuid4(),
        buyer_id=buyer.id,
        provider=provider,
        total_cents=pricing.total_cents,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        expires_at=_now() + timedelta(minutes=settings.reservation_ttl_minutes),
        offer_id=agreed.offer_id if agreed else None,
    )
    dest = pricing.destination
    thumbs = await _thumbs(db, [line.listing_id for line in lines])
    orders: list[Order] = []
    children: list[OrderItem | OrderEvent | StockReservation] = []
    for draft in pricing.drafts:
        order = Order(
            id=uuid.uuid4(),
            checkout_id=checkout.id,
            buyer_id=buyer.id,
            seller_id=draft.seller_id,
            items_cents=draft.items_cents,
            shipping_cents=draft.shipping_cents,
            discount_cents=draft.discount_cents,
            coupon_id=draft.coupon_id,
            total_cents=draft.total_cents,
            # Commission on what the buyer pays for the items, after the seller's discount.
            platform_fee_cents=platform_fee(
                draft.items_cents - draft.discount_cents, settings.platform_fee_bps
            ),
            shipping_service=draft.shipping_service,
            shipping_days=draft.shipping_days,
            ship_to=f"{dest.name} - {dest.state}" if dest and draft.shipping_service else None,
        )
        orders.append(order)
        for priced in draft.lines:
            children.append(
                OrderItem(
                    order_id=order.id,
                    listing_id=priced.line.listing_id,
                    variant_id=priced.line.variant_id,
                    title=priced.listing.title,
                    variant_name=priced.variant_name,
                    unit_price_cents=priced.unit_price_cents,
                    quantity=priced.line.quantity,
                    shipping_cents=priced.shipping_cents,
                    thumb_key=thumbs.get(priced.line.listing_id),
                )
            )
        children.append(
            OrderEvent(order_id=order.id, to_status=OrderStatus.AWAITING_PAYMENT, actor="buyer")
        )
    children += [
        StockReservation(
            checkout_id=checkout.id,
            listing_id=line.listing_id,
            variant_id=line.variant_id,
            quantity=line.quantity,
        )
        for line in lines
    ]
    try:
        # Parents first: the unit of work does not order rows of unrelated mappers by their
        # foreign keys.
        db.add(checkout)
        await db.flush()
        db.add_all(orders)
        await db.flush()
        db.add_all(children)
        await db.flush()
    except IntegrityError as exc:
        if "uq_checkouts_buyer_id" not in str(exc.orig):
            raise
        # Same key sent twice at the same time: the other request won. The client retries and
        # gets that checkout.
        raise Conflict(
            "A checkout with this Idempotency-Key is being created. Retry.",
            code="idempotency_in_progress",
        ) from None
    await db.refresh(checkout, ["orders", "attempts"])
    for order in checkout.orders:
        await db.refresh(order, ["items"])
    return checkout, True


async def _thumbs(db: AsyncSession, listing_ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    rows = await db.execute(
        select(ListingPhoto.listing_id, ListingPhoto.key_thumb)
        .where(ListingPhoto.listing_id.in_(listing_ids))
        .order_by(ListingPhoto.listing_id, ListingPhoto.position)
        .ext(distinct_on(ListingPhoto.listing_id))
    )
    return {lid: key for lid, key in rows}


async def _check_open_checkouts(db: AsyncSession, buyer: User, lines: list[Line]) -> None:
    """Refuse a checkout past the open-checkout caps (security/limits.py), so one account
    cannot hold a seller's stock through a pile of unpaid checkouts."""
    # One checkout at a time per buyer, so concurrent requests cannot both pass the count.
    await db.execute(select(User.id).where(User.id == buyer.id).with_for_update(key_share=True))
    open_ids = select(Checkout.id).where(
        Checkout.buyer_id == buyer.id,
        Checkout.status == CheckoutStatus.PENDING,
        Checkout.expires_at > _now(),
    )
    total = (await db.execute(select(func.count()).select_from(open_ids.subquery()))).scalar_one()
    if total >= MAX_OPEN_CHECKOUTS:
        raise Conflict(
            "Finish or cancel an open checkout before starting another.",
            code="too_many_open_checkouts",
            limit=MAX_OPEN_CHECKOUTS,
        )
    held = await db.execute(
        select(StockReservation.listing_id, func.count(StockReservation.checkout_id.distinct()))
        .where(
            StockReservation.checkout_id.in_(open_ids),
            StockReservation.listing_id.in_({line.listing_id for line in lines}),
            StockReservation.released_at.is_(None),
        )
        .group_by(StockReservation.listing_id)
    )
    for listing_id, count in held:
        if count >= MAX_OPEN_CHECKOUTS_PER_LISTING:
            raise Conflict(
                "You already have open checkouts for this listing.",
                code="too_many_open_checkouts_listing",
                listing_id=str(listing_id),
                limit=MAX_OPEN_CHECKOUTS_PER_LISTING,
            )


async def _check_card_declines(db: AsyncSession, buyer: User) -> None:
    """Pause card payments for an account after repeated declines (card testing)."""
    now = _now()
    recent = (
        (
            await db.execute(
                select(PaymentAttempt.created_at)
                .join(Checkout, Checkout.id == PaymentAttempt.checkout_id)
                .where(
                    Checkout.buyer_id == buyer.id,
                    PaymentAttempt.method == "card",
                    PaymentAttempt.status == AttemptStatus.FAILED,
                    PaymentAttempt.created_at > now - CARD_DECLINE_WINDOW,
                )
                .order_by(PaymentAttempt.created_at.desc())
                .limit(MAX_CARD_DECLINES)
            )
        )
        .scalars()
        .all()
    )
    if len(recent) >= MAX_CARD_DECLINES:
        # Allowed again once the oldest of these declines leaves the window.
        wait = recent[-1] + CARD_DECLINE_WINDOW - now
        raise TooManyRequests(
            max(1, int(wait.total_seconds())),
            "Too many declined card payments. Try again later or pay with Pix.",
            code="card_declines",
        )


async def get_checkout_for_buyer(db: AsyncSession, checkout_id: uuid.UUID, buyer: User) -> Checkout:
    checkout = await db.get(Checkout, checkout_id)
    if checkout is None or checkout.buyer_id != buyer.id:
        raise NotFound("Checkout not found.")
    return checkout


async def start_payment(
    db: AsyncSession,
    registry: PaymentRegistry,
    checkout: Checkout,
    buyer: User,
    method: Method,
    card: CardData | None,
    max_installments: int = 12,
) -> PaymentAttempt:
    if checkout.status != CheckoutStatus.PENDING or checkout.expires_at <= _now():
        raise Conflict("This checkout is no longer open for payment.", code="checkout_closed")
    provider = registry.get(checkout.provider)
    if method not in provider.methods:
        raise AppError("Payment method not available for this provider.", code="bad_method")
    if method == "card" and card is None and "element" not in provider.methods:
        raise AppError("Card details are required.", code="card_required")
    if card is not None and card.installments > max_installments:
        raise AppError(
            f"At most {max_installments} installments.",
            code="too_many_installments",
            max_installments=max_installments,
        )

    # Reuse an open attempt for the same method (a Stripe PaymentIntent handles retries itself;
    # a Pix QR code stays valid until it expires).
    for attempt in checkout.attempts:
        if attempt.method == method and attempt.status == AttemptStatus.PENDING and card is None:
            return attempt
    if method == "card":
        await _check_card_declines(db, buyer)

    remaining = int((checkout.expires_at - _now()).total_seconds())
    result = await provider.start(
        CheckoutRef(
            checkout_id=str(checkout.id),
            amount_cents=checkout.total_cents,
            currency=checkout.currency,
            buyer_email=buyer.email,
            description=f"tradepost checkout {str(checkout.id)[:8]}",
            expires_in_seconds=max(remaining, 60),
        ),
        method,
        card,
    )
    attempt = PaymentAttempt(
        id=uuid.uuid4(),
        checkout_id=checkout.id,
        provider=provider.name,
        provider_ref=result.provider_ref,
        method=result.method,
        status=AttemptStatus.PENDING,
        amount_cents=checkout.total_cents,
        installments=card.installments if card is not None else None,
        client_data=result.client_data,
        status_detail=result.status_detail,
    )
    try:
        async with db.begin_nested():
            db.add(attempt)
    except IntegrityError:
        # Two requests started the same payment at once and the provider's idempotency key
        # returned the same payment to both: keep the one already stored.
        existing = await find_attempt(db, provider.name, result.provider_ref)
        assert existing is not None
        return existing
    if result.status != AttemptStatus.PENDING:
        await apply_status(
            db,
            registry,
            attempt,
            StatusResult(result.status, result.charge_ref, result.status_detail),
        )
    await db.refresh(checkout, ["attempts", "orders"])
    return attempt


# --- applying provider results ---------------------------------------------------------------

_ATTEMPT_TRANSITIONS: dict[AttemptStatus, set[AttemptStatus]] = {
    AttemptStatus.PENDING: {
        AttemptStatus.SUCCEEDED,
        AttemptStatus.FAILED,
        AttemptStatus.CANCELLED,
    },
    # A cancel can race a payment the buyer just made; the payment wins.
    AttemptStatus.CANCELLED: {AttemptStatus.SUCCEEDED},
    AttemptStatus.FAILED: {AttemptStatus.SUCCEEDED},
    AttemptStatus.SUCCEEDED: {AttemptStatus.REFUNDED},
    AttemptStatus.REFUNDED: set(),
}


async def find_attempt(db: AsyncSession, provider: str, provider_ref: str) -> PaymentAttempt | None:
    return (
        await db.execute(
            select(PaymentAttempt).where(
                PaymentAttempt.provider == provider, PaymentAttempt.provider_ref == provider_ref
            )
        )
    ).scalar_one_or_none()


async def apply_status(
    db: AsyncSession, registry: PaymentRegistry, attempt: PaymentAttempt, result: StatusResult
) -> None:
    """Apply a provider-reported status to an attempt and its checkout. Idempotent."""
    # Lock order: checkout, then attempt. Every writer of either takes them in this order.
    checkout = (
        await db.execute(
            select(Checkout)
            .where(Checkout.id == attempt.checkout_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    attempt = (
        await db.execute(
            select(PaymentAttempt)
            .where(PaymentAttempt.id == attempt.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()

    new = result.status
    if new == attempt.status:
        if result.charge_ref and not attempt.charge_ref:
            attempt.charge_ref = result.charge_ref
        return
    if new not in _ATTEMPT_TRANSITIONS[attempt.status]:
        log.info("payment_transition_ignored", attempt=str(attempt.id), old=attempt.status, new=new)
        return

    attempt.status = new
    attempt.status_detail = result.status_detail
    if result.charge_ref:
        attempt.charge_ref = result.charge_ref
    log.info("payment_status", attempt=str(attempt.id), checkout=str(checkout.id), status=new)

    if new != AttemptStatus.SUCCEEDED:
        return
    if checkout.status == CheckoutStatus.PENDING:
        await _mark_paid(db, checkout, attempt)
        return
    if checkout.paid_attempt_id == attempt.id:
        return
    # Paid twice, or paid after the reservation was released: give the money back.
    reason = "double_payment" if checkout.status == CheckoutStatus.PAID else "late_payment"
    provider = registry.get(attempt.provider)
    await provider.refund(attempt.provider_ref, attempt.amount_cents, f"refund-{attempt.id}")
    attempt.status = AttemptStatus.REFUNDED
    attempt.status_detail = reason
    await notify(
        db,
        checkout.buyer_id,
        "payment_refunded",
        {"checkout_id": str(checkout.id), "amount_cents": attempt.amount_cents, "reason": reason},
    )
    log.warning("payment_refunded", attempt=str(attempt.id), reason=reason)


async def _mark_paid(db: AsyncSession, checkout: Checkout, attempt: PaymentAttempt) -> None:
    now = _now()
    checkout.status = CheckoutStatus.PAID
    checkout.paid_at = now
    checkout.paid_attempt_id = attempt.id
    await db.execute(
        update(StockReservation)
        .where(StockReservation.checkout_id == checkout.id, StockReservation.released_at.is_(None))
        .values(consumed_at=now)
    )
    await db.refresh(checkout, ["orders"])
    listing_ids: list[uuid.UUID] = []
    for order in checkout.orders:
        _transition(db, order, OrderStatus.PAID, actor="provider")
        order.paid_at = now
        await notify(db, order.seller_id, "order_paid", order_summary(order))
        await notify(db, order.buyer_id, "purchase_confirmed", order_summary(order))
        await _ledger(db, order, LedgerKind.SALE, order.total_cents, attempt.provider_ref)
        await _ledger(db, order, LedgerKind.PLATFORM_FEE, -order.platform_fee_cents, None)
        listing_ids += [item.listing_id for item in order.items]
    await db.execute(
        delete(CartItem).where(
            CartItem.user_id == checkout.buyer_id, CartItem.listing_id.in_(listing_ids)
        )
    )


async def _ledger(
    db: AsyncSession, order: Order, kind: LedgerKind, amount: int, provider_ref: str | None
) -> None:
    stmt = insert(LedgerEntry).values(
        order_id=order.id,
        seller_id=order.seller_id,
        kind=kind,
        amount_cents=amount,
        provider_ref=provider_ref,
    )
    await db.execute(stmt.on_conflict_do_nothing(index_elements=["order_id", "kind"]))


_ORDER_TRANSITIONS: dict[OrderStatus, set[OrderStatus]] = {
    OrderStatus.AWAITING_PAYMENT: {OrderStatus.PAID, OrderStatus.CANCELLED},
    OrderStatus.PAID: {OrderStatus.SHIPPED, OrderStatus.REFUNDED},
    # A dispute refunds a shipped or delivered order in full.
    OrderStatus.SHIPPED: {OrderStatus.DELIVERED, OrderStatus.REFUNDED},
    OrderStatus.DELIVERED: {OrderStatus.REFUNDED},
    OrderStatus.CANCELLED: set(),
    OrderStatus.REFUNDED: set(),
}


def _transition(
    db: AsyncSession, order: Order, to: OrderStatus, *, actor: str, note: str | None = None
) -> None:
    if to not in _ORDER_TRANSITIONS[order.status]:
        raise Conflict(
            f"An order that is {order.status.value.replace('_', ' ')} cannot become "
            f"{to.value.replace('_', ' ')}.",
            code="invalid_transition",
        )
    db.add(
        OrderEvent(
            order_id=order.id, from_status=order.status, to_status=to, actor=actor, note=note
        )
    )
    order.status = to
    if to in (OrderStatus.CANCELLED, OrderStatus.REFUNDED, OrderStatus.DELIVERED):
        order.closed_at = _now()


# --- closing unpaid checkouts ----------------------------------------------------------------


async def close_unpaid(
    db: AsyncSession,
    registry: PaymentRegistry,
    checkout: Checkout,
    *,
    final: CheckoutStatus,
    note: str,
) -> Checkout:
    """Expire or cancel a pending checkout and return its stock.

    Open attempts are checked and cancelled at the provider first: a payment that already went
    through wins over the expiry."""
    provider = registry.get(checkout.provider)
    still_open = False
    for attempt in list(checkout.attempts):
        if attempt.status not in (AttemptStatus.PENDING, AttemptStatus.FAILED):
            continue
        status = await provider.get_status(attempt.provider_ref)
        if status.status == AttemptStatus.PENDING:
            status = await provider.cancel(attempt.provider_ref)
        await apply_status(db, registry, attempt, status)
        still_open = still_open or status.status == AttemptStatus.PENDING

    if (
        still_open
        and final == CheckoutStatus.EXPIRED
        and checkout.expires_at > _now() - EXPIRY_GRACE
    ):
        # A payment is being processed and can no longer be cancelled (a Pix under review, for
        # instance). Keep the stock a little longer; the next tick looks again. After the grace
        # period the checkout closes anyway and a late payment is refunded.
        return checkout

    checkout = (
        await db.execute(
            select(Checkout)
            .where(Checkout.id == checkout.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if checkout.status != CheckoutStatus.PENDING:
        return checkout

    reservations = (
        await db.execute(
            select(StockReservation).where(
                StockReservation.checkout_id == checkout.id,
                StockReservation.released_at.is_(None),
                StockReservation.consumed_at.is_(None),
            )
        )
    ).scalars()
    now = _now()
    for reservation in sorted(reservations, key=lambda r: r.listing_id):
        await release_stock(
            db, reservation.listing_id, reservation.variant_id, reservation.quantity
        )
        reservation.released_at = now
    checkout.status = final
    checkout.closed_at = now
    await db.refresh(checkout, ["orders"])
    for order in checkout.orders:
        _transition(db, order, OrderStatus.CANCELLED, actor="system", note=note)
        if order.coupon_id is not None:
            await release_use(db, order.coupon_id)
    return checkout


# --- order lifecycle after payment -----------------------------------------------------------


async def get_order(db: AsyncSession, order_id: uuid.UUID, user: User) -> Order:
    order = await db.get(Order, order_id)
    if order is None or user.id not in (order.buyer_id, order.seller_id):
        raise NotFound("Order not found.")
    return order


async def _locked_order(db: AsyncSession, order_id: uuid.UUID) -> Order:
    return (
        await db.execute(
            select(Order)
            .where(Order.id == order_id)
            .with_for_update(of=Order)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def mark_shipped(db: AsyncSession, order: Order, seller: User, tracking: str) -> Order:
    if order.seller_id != seller.id:
        raise Forbidden("Only the seller can ship this order.")
    order = await _locked_order(db, order.id)
    _transition(db, order, OrderStatus.SHIPPED, actor="seller", note=tracking)
    order.tracking_code = tracking
    await notify(
        db, order.buyer_id, "order_shipped", {**order_summary(order), "tracking_code": tracking}
    )
    order.shipped_at = _now()
    return order


async def confirm_delivery(db: AsyncSession, order: Order, buyer: User) -> Order:
    if order.buyer_id != buyer.id:
        raise Forbidden("Only the buyer can confirm delivery.")
    order = await _locked_order(db, order.id)
    _transition(db, order, OrderStatus.DELIVERED, actor="buyer")
    order.delivered_at = _now()
    await notify(db, order.seller_id, "order_delivered", order_summary(order))
    return order


async def refund_order(
    db: AsyncSession, registry: PaymentRegistry, order: Order, seller: User
) -> Order:
    """Seller cancels a paid order before shipping: the buyer gets the order total back."""
    if order.seller_id != seller.id:
        raise Forbidden("Only the seller can cancel this order.")
    order = await _locked_order(db, order.id)
    _transition(db, order, OrderStatus.REFUNDED, actor="seller", note="cancelled by seller")
    checkout = order.checkout
    attempt = await db.get(PaymentAttempt, checkout.paid_attempt_id)
    assert attempt is not None
    provider = registry.get(attempt.provider)
    await provider.refund(attempt.provider_ref, order.total_cents, f"refund-order-{order.id}")
    await _ledger(db, order, LedgerKind.REFUND, -order.total_cents, attempt.provider_ref)
    await _ledger(db, order, LedgerKind.FEE_REVERSAL, order.platform_fee_cents, None)
    await notify(db, order.buyer_id, "order_refunded", order_summary(order))
    for item in order.items:
        await release_stock(db, item.listing_id, item.variant_id, item.quantity)
    return order
