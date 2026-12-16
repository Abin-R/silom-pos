"""Customer-service orders: the rules behind the take-order page.

A CS order (:class:`~bravepos.models.CsOrder`) is a draft until it is paid, and
a draft holds no stock and counts nowhere.  Paying it rings up a normal sale at
the CS team branch through :func:`~bravepos.orders.create_order_from_items` —
the same path a till sale takes, so stock, reports, the daily PEAK
consolidation and loyalty all see it the way they see any sale.

* **Placed when paid.**  Beam QR / Beam card: when Beam confirms
  (:func:`record_beam_payment`).  Transfer and cash: when CS places it
  (:func:`place`), since neither can be verified.
* **Edited after payment**: the sale is voided (its stock goes back, its PEAK
  day is flagged) and a corrected one rung up; the old order number goes into
  ``sale_history``.  If the price went up, the difference is outstanding and is
  paid with a top-up Beam link; the kitchen does not wait for it.
* **Cancelled**: the sale is voided.  Money back is handled by hand.
* **Transfer slips** are photos kept with the order (:func:`add_slip`).
* **Prices are the server's.**  Every save re-reads the CS branch's own product
  and add-on prices; what the page sends is only which products and how many.

Order sources and tags are fixed here, not edited anywhere: they are labels
(accounting reads the tags) and change with a code change.
"""
from __future__ import annotations

import datetime
import json
import logging
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import customers, distance, seatalk
from .gateways import BEAM_CARD_METHOD, BEAM_QR_METHOD, compute_order_charges, get_shop_settings
from .models import AddOn, AddOnCategory, Branch, CsOrder, CsSlip, Customer, Order, Product, Staff
from .orders import create_order_from_items, return_bill_stock
from .peak import flag_branch_day_for_reissue

logger = logging.getLogger("bravepos")

# code -> (label, a chat link is required)
SOURCES = {
    "line": ("LINE", True),
    "instagram": ("IG", True),
    "facebook": ("FB", True),
    "shop": ("Shop", False),
    "corporate": ("Corporate Order", False),
    "marketing": ("Marketing Department", False),
    "compensation": ("Compensation", False),
    "hr": ("HR Department", False),
    "tiktok_shop": ("TikTok Shop", False),
}

# code -> label.  VIP and Owner were never used and are not carried over.
TAGS = {
    "free": "FREE",
    "corporate": "Corporate",
    "marketing": "Marketing",
    "hr": "HR Department",
    "staff_only": "Staff Only",
    "advance_corporate": "Advance Corporate",
    "no_receipt_corporate": "No Receipt Corporate",
}

# CsOrder.payment_method -> Order.payment_method, as a till sale spells it.
SALE_METHOD = {
    "beam_qr": BEAM_QR_METHOD,
    "beam_card": BEAM_CARD_METHOD,
    "transfer": "Transfer",
    "cash": "Cash",
}
BEAM = ("beam_qr", "beam_card")
REFERENCE_PREFIX = "CS"
REFERENCE_DIGITS = 6
REFERENCE_RETRIES = 6
ZERO = Decimal("0")


class CsOrderError(Exception):
    """A request the rules refuse.  ``errors`` lists every reason, worded for CS."""

    def __init__(self, errors):
        self.errors = [errors] if isinstance(errors, str) else list(errors)
        super().__init__("; ".join(self.errors))


def cs_branch():
    """The CS team branch, or :class:`CsOrderError` when none is ticked."""
    branch = Branch.objects.filter(is_cs=True, active=True).order_by("name").first()
    if branch is None:
        raise CsOrderError("No branch is ticked as the CS team branch.")
    return branch


def default_pickup_branch():
    """Where orders are collected from, and deliveries leave: BIO HOUSE."""
    from .views import SHOPSTER_BRANCH_NAME
    return Branch.objects.filter(name__iexact=SHOPSTER_BRANCH_NAME).first()


# ── Money ───────────────────────────────────────────────────────────────────
def _money(value, field="amount") -> Decimal:
    try:
        amount = Decimal(str(value if value not in (None, "") else 0)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise CsOrderError(f"{field} must be a number.")
    if amount < 0:
        raise CsOrderError(f"{field} cannot be negative.")
    return amount


def _line_key(product_id, name, add_ons):
    """What makes two cart lines the same line: the product (or, for a line
    imported from Shopster with no product here, its name) and its add-ons."""
    return (str(product_id) if product_id else "name:" + (name or ""),
            tuple(sorted(str(a.get("add_on_id")) if a.get("add_on_id") else "name:" + (a.get("name") or "")
                         for a in add_ons or [] if isinstance(a, dict))))


def normalize_items(branch, raw_items, previous=None):
    """The cart as the server prices it: only this branch's products and
    add-ons, at this branch's prices, whole quantities of at least one.

    A line already on the order (``previous``) keeps the price it was sold at
    and its add-ons as they are; only its quantity follows the page.  Saving a
    paid order must not re-price it at today's prices, and a line imported
    from Shopster (a variant option, a product not sold here) stays intact.
    Shopster kept the cart's prices the same way."""
    if not isinstance(raw_items, list):
        raise CsOrderError("Items must be a list.")
    kept = {}
    for line in previous or []:
        kept.setdefault(_line_key(line.get("product_id"), line.get("name"), line.get("add_ons")), []).append(line)
    plan, fresh = [], []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        same = kept.get(_line_key(it.get("product_id"), it.get("name"), it.get("add_ons")))
        if same:
            line = dict(same.pop(0))
            try:
                qty = int(it.get("qty", 1))
            except (TypeError, ValueError):
                qty = 0
            if qty < 1:
                raise CsOrderError(f"{line.get('name') or 'A product'}: quantity must be at least 1.")
            line["qty"] = qty
            plan.append(line)
        elif it.get("product_id"):
            fresh.append(it)
            plan.append(None)
    priced = iter(_price_new_lines(branch, fresh))
    return [line if line is not None else next(priced) for line in plan]


def _price_new_lines(branch, raw_items):
    wanted = [it for it in raw_items if isinstance(it, dict) and it.get("product_id")]
    products = {str(p.id): p for p in Product.objects.filter(
        branch=branch, id__in=[str(it["product_id"]) for it in wanted])}
    add_on_ids = {str(a.get("add_on_id")) for it in wanted for a in (it.get("add_ons") or [])
                  if isinstance(a, dict) and a.get("add_on_id")}
    add_ons = {str(a.id): a for a in AddOn.objects.filter(branch=branch, id__in=add_on_ids)} \
        if add_on_ids else {}
    out, errors = [], []
    for it in wanted:
        product = products.get(str(it["product_id"]))
        if product is None:
            errors.append(f"{it.get('name') or 'A product'} is not sold by the CS branch.")
            continue
        try:
            qty = int(it.get("qty", 1))
        except (TypeError, ValueError):
            qty = 0
        if qty < 1:
            errors.append(f"{product.name}: quantity must be at least 1.")
            continue
        line_add_ons = []
        for a in it.get("add_ons") or []:
            add_on = add_ons.get(str(a.get("add_on_id"))) if isinstance(a, dict) else None
            if add_on is None:
                errors.append(f"{product.name}: an add-on is not offered by the CS branch.")
                continue
            line_add_ons.append({"add_on_id": str(add_on.id), "name": add_on.name,
                                 "price": str(add_on.price), "qty": 1})
        out.append({"product_id": str(product.id), "name": product.name,
                    "price": str(product.price), "qty": qty, "add_ons": line_add_ons})
    if errors:
        raise CsOrderError(errors)
    return out


def items_subtotal(items) -> Decimal:
    total = ZERO
    for it in items:
        unit = Decimal(it["price"]) + sum((Decimal(a["price"]) * a.get("qty", 1)
                                           for a in it.get("add_ons") or []), ZERO)
        total += unit * it["qty"]
    return total


def reward_discount_for(reward, gross):
    """What one CRM reward takes off, worked out here as the till does — never
    taken from the page.  ``fixed``: baht off; ``percent``: per cent of the
    order, capped at the reward's maximum; a free-item or other reward takes
    nothing off the price."""
    if not isinstance(reward, dict):
        return ZERO
    try:
        value = Decimal(str(reward.get("discount_value") or 0))
    except InvalidOperation:
        return ZERO
    kind = reward.get("kind")
    if kind == "fixed":
        off = value
    elif kind == "percent":
        off = gross * value / 100
        cap = reward.get("max_discount_amount")
        if cap not in (None, ""):
            off = min(off, Decimal(str(cap)))
    else:
        return ZERO
    return max(min(off, gross), ZERO).quantize(Decimal("0.01"))


def _below_reward_minimum(cs):
    """A reward whose minimum order the products don't reach takes nothing off
    (Shopster refused it); placing says so until it is taken off."""
    reward = cs.crm_reward if isinstance(cs.crm_reward, dict) else None
    if not reward or reward.get("min_order_amount") in (None, ""):
        return False
    try:
        return items_subtotal(cs.items) < Decimal(str(reward["min_order_amount"]))
    except InvalidOperation:
        return False


def price(cs):
    """Work out and store ``goods_total`` and ``total`` from the cart, the
    delivery fee, the extra charge and the discounts.  A Beam card payment adds
    the card fee the till adds, so the total is what the customer pays."""
    gross = items_subtotal(cs.items) + cs.delivery_fee + cs.extra_charge
    # As Shopster did: a reward is worked out on the products and charges after
    # the typed discount, never on the delivery fee.
    reward_base = max(items_subtotal(cs.items) + cs.extra_charge - cs.extra_discount, ZERO)
    cs.reward_discount = (ZERO if _below_reward_minimum(cs) else
                          min(reward_discount_for(cs.crm_reward, reward_base), max(gross - cs.extra_discount, ZERO)))
    discount = min(cs.extra_discount + cs.reward_discount, gross)
    cs.goods_total = gross - discount
    settings = get_shop_settings()
    charges = compute_order_charges(
        cs.goods_total, is_card=cs.payment_method == "beam_card", settings=settings,
        fee_percent=settings.beam_card_fee_percent if cs.payment_method == "beam_card" else None)
    cs.total = charges["total"]
    return charges


# ── Saving what CS typed ────────────────────────────────────────────────────
EDITABLE = (
    "customer_name", "phone", "source", "source_name", "chat_url", "tags",
    "is_delivery", "pickup_branch_id", "delivery_at", "address", "address_info",
    "lat", "lng", "recipient_name", "recipient_phone", "vehicle", "delivery_quote",
    "delivery_fee", "driver_id", "extra_discount", "extra_discount_reason",
    "extra_charge", "extra_charge_reason", "crm_reward",
    "payment_method", "customer_note", "internal_note", "tax_invoice",
)


def _apply(cs, data):
    """Copy ``data`` onto ``cs`` (only the keys it carries), checking each."""
    tags_before = set(cs.tags or ())
    errors = []
    for key in EDITABLE:
        if key not in data:
            continue
        value = data[key]
        if key in ("delivery_fee", "extra_discount", "extra_charge"):
            value = _money(value, key.replace("_", " "))
        elif key == "delivery_quote":
            value = _money(value, "delivery quote") if value not in (None, "") else None
        elif key in ("lat", "lng"):
            value = Decimal(str(value)).quantize(Decimal("0.000001")) if value not in (None, "") else None
        elif key == "source" and value and value not in SOURCES:
            errors.append(f"Unknown order source {value!r}.")
            continue
        elif key == "tags":
            value = [t for t in (value or []) if t in TAGS]
        elif key == "payment_method" and value not in dict(CsOrder.PAYMENT_CHOICES):
            errors.append(f"Unknown payment method {value!r}.")
            continue
        elif key == "vehicle" and value not in dict(CsOrder.VEHICLE_CHOICES):
            errors.append(f"Unknown vehicle {value!r}.")
            continue
        elif key == "phone":
            value = customers.to_e164(value) or ""
        elif isinstance(value, str):
            value = value.strip()
        setattr(cs, key, value)
    if errors:
        raise CsOrderError(errors)
    if "items" in data:
        cs.items = normalize_items(cs.branch, data["items"], previous=cs.items)
    if not cs.is_delivery:
        # A pickup has no delivery: no fee, no Lalamove quote, no driver
        # (Shopster's page zeroed the fee on switching to pickup).
        cs.delivery_fee, cs.delivery_quote, cs.driver_id = ZERO, None, None
    # An order imported from Shopster keeps the source it was billed under
    # unless CS changes its tags: an address edit must not move it.
    if cs.shopster_order_id is None or set(cs.tags or ()) != tags_before:
        apply_tag_rules(cs)


# Tags that decide the order's source, and with it how PEAK files it
# (bravepos.cs_peak keys on the source).  Shopster's take-order page forced
# these, which is why source and tag always agreed in its data; without them a
# "Marketing" order left on LINE would be filed as LINE revenue at full price.
# First match wins, in Shopster's order (FREE + Marketing → Compensation).
TAG_SOURCES = (
    ("free", "compensation"),
    ("corporate", "corporate"), ("advance_corporate", "corporate"), ("no_receipt_corporate", "corporate"),
    ("marketing", "marketing"),
    ("hr", "hr"),
    ("staff_only", "shop"),
)
# Internal orders nobody pays for at a counter: recorded as cash, as in Shopster.
CASH_TAGS = {"marketing", "hr"}
# The same departments chosen as the source, with or without the tag: they are
# paid by the department, never by Beam or transfer (owner, 2026-12-14).
CASH_SOURCES = {"marketing", "hr"}
# Shopster's "Staff Only" discounts, offered as presets with that tag: a share
# off the products, filled in as the extra discount with this reason.
STAFF_DISCOUNTS = (("Staff discount 25%", 25), ("QC fail 50%", 50))


def tag_source(tags):
    """The source the tags set, or None when none of them does."""
    tags = set(tags or ())
    return next((source for tag, source in TAG_SOURCES if tag in tags), None)


def apply_tag_rules(cs):
    forced = tag_source(cs.tags)
    if forced:
        cs.source = forced
    if set(cs.tags or ()) & CASH_TAGS or cs.source in CASH_SOURCES:
        cs.payment_method = "cash"


def placing_errors(cs):
    """Everything that stops a draft from being placed (a draft saves anyway)."""
    errors = []
    if not cs.items:
        errors.append("The order has no products.")
    if not cs.source:
        errors.append("Choose where the order came from.")
    elif SOURCES[cs.source][1] and not cs.chat_url:
        errors.append(f"A {SOURCES[cs.source][0]} order needs its chat link.")
    if cs.source != "shop" and not cs.phone:
        errors.append("The customer's phone number is required.")
    # A Thai number of the wrong length (owner, 2026-12-16): the CRM refuses
    # it, so the customer would never get their points.  Not for a marketplace
    # order, which is imported as the marketplace sent it.
    if cs.phone and not cs.channel_order_id:
        bad = customers.thai_phone_error(cs.phone)
        if bad:
            errors.append(bad)
    if not cs.customer_name:
        errors.append("The customer's name is required.")
    if cs.is_delivery:
        if not cs.address:
            errors.append("A delivery needs an address.")
        # A marketplace order is shipped by its carrier from the address
        # alone (TikTok: Inter Express); the pin is for Lalamove quotes.
        if (cs.lat is None or cs.lng is None) and not (cs.channel_order_id or cs.shopster_order_id):
            errors.append("A delivery needs its map pin.")
    if cs.source != "shop" and cs.delivery_at is None:
        errors.append("Choose the delivery or pickup date and time.")
    reward = cs.crm_reward if isinstance(cs.crm_reward, dict) else None
    if reward and reward.get("min_order_amount") not in (None, ""):
        if items_subtotal(cs.items) < Decimal(str(reward["min_order_amount"])):
            errors.append(f"The reward \u201c{reward.get('title', '')}\u201d needs an order of at least "
                          f"\u0e3f{reward['min_order_amount']}.")
    # A marketplace order was paid to the marketplace, and one imported from
    # Shopster was paid before the switch (its slip is in Shopster).
    if (cs.payment_method == "transfer" and not (cs.channel_order_id or cs.shopster_order_id)
            and not (cs.pk and cs.slips.filter(kind="payment").exists())):
        errors.append("A transfer needs its payment slip.")
    return errors


def _next_reference():
    last = (CsOrder.objects.filter(reference__startswith=REFERENCE_PREFIX)
            .order_by("-reference").values_list("reference", flat=True).first())
    n = int(last[len(REFERENCE_PREFIX):]) + 1 if last and last[len(REFERENCE_PREFIX):].isdigit() else 1
    return f"{REFERENCE_PREFIX}{n:0{REFERENCE_DIGITS}d}"


def _link_customer(cs):
    """Point the order at the customer book entry for its phone, adding one."""
    if not cs.phone:
        cs.customer = None
        return
    customer = Customer.objects.filter(phone=cs.phone).first()
    if customer is None:
        customer = Customer.objects.create(branch=cs.branch, name=cs.customer_name or cs.phone,
                                           phone=cs.phone)
    cs.customer = customer


def save_draft(data, staff, cs=None):
    """Create (``cs`` None) or update a draft.  Nothing is checked beyond each
    value making sense: a draft may be half-filled."""
    name = getattr(staff, "name", "") or ""
    with transaction.atomic():
        if cs is None:
            cs = CsOrder(branch=cs_branch(), created_by=staff if getattr(staff, "pk", None) else None,
                         created_by_name=name, pickup_branch=default_pickup_branch())
        elif cs.status != "draft":
            raise CsOrderError("Only a draft is saved this way; a paid order is edited.")
        else:
            cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        pin_before = (cs.lat, cs.lng, cs.vehicle) if cs.pk else None
        _apply(cs, data)
        distance.refresh(cs, pin_before)
        _link_customer(cs)
        price(cs)
        cs.updated_by_name = name
        if cs.reference:
            cs.save()
            return retire_stale_links(cs)
        for _ in range(REFERENCE_RETRIES):
            cs.reference = _next_reference()
            try:
                with transaction.atomic():
                    cs.save()
                return cs
            except IntegrityError:
                continue
        raise CsOrderError("Could not number the order; try again.")


# ── Ringing it up ───────────────────────────────────────────────────────────
def _sale_lines(cs):
    """The sale's lines: the products (with add-ons), then the delivery fee and
    the extra charge as lines of their own, so the receipt and the daily
    consolidation show them."""
    lines = [dict(it) for it in cs.items]
    if cs.delivery_fee:
        lines.append({"product_id": None, "name": "Delivery fee", "price": str(cs.delivery_fee), "qty": 1})
    if cs.extra_charge:
        lines.append({"product_id": None, "name": cs.extra_charge_reason or "Extra charge",
                      "price": str(cs.extra_charge), "qty": 1})
    return lines


def _ring_sale(cs, staff, gateway_ids=None):
    charges = price(cs)
    lines = _sale_lines(cs)
    subtotal = items_subtotal(cs.items) + cs.delivery_fee + cs.extra_charge
    discount = subtotal - cs.goods_total
    return create_order_from_items(
        branch=cs.branch, items=lines, payment_method=SALE_METHOD[cs.payment_method],
        goods_total=cs.goods_total, charges=charges, subtotal=subtotal,
        discount_type="amount" if discount else "none",
        discount_value=discount, discount_amount=discount,
        paid_amount=charges["total"], source="cs",
        staff=getattr(staff, "name", "") or cs.updated_by_name,
        customer_id=cs.customer_id, customer_name=cs.customer_name,
        gateway_ids=gateway_ids or {}, trust_item_prices=True, shift=None,
    )


def _void_sale(order, staff, reason):
    """Void a CS order's sale the way the till voids a bill: stock back, the
    PEAK day flagged if it was already filed."""
    with transaction.atomic():
        order = Order.objects.select_for_update().get(pk=order.pk)
        if order.status == "cancel":
            return order
        # A stock movement can only name a real account; an import has none.
        return_bill_stock(order, staff if isinstance(staff, Staff) else None)
        order.status = "cancel"
        order.cancel_type = "void"
        order.stock_returned = True
        order.voided_by = getattr(staff, "name", "") or ""
        order.voided_at = timezone.now()
        order.save(update_fields=["status", "cancel_type", "stock_returned", "voided_by", "voided_at"])
    flag_branch_day_for_reissue(order)
    # Points and any confirmed reward go back once the void is committed.
    transaction.on_commit(lambda: _reverse_loyalty(order.pk, reason))
    logger.info("CS sale %s voided: %s", order.order_number, reason)
    return order


# ── Loyalty (CRM) ───────────────────────────────────────────────────────────
# As at the till (bravepos.loyalty): the CRM is read-only, one reward per bill,
# and a loyalty call never costs a sale — filing runs after the commit and
# never raises.  CS differs in three ways (decided 2026-12-02): points are
# earned on the goods only (no points on the delivery fee), the sale is filed
# as "online", and CS's extra discount does not stop a reward (the reward's
# minimum is checked against the products alone).  As in instamator, a
# marketplace order earns nothing: the marketplace owns that customer.
NO_LOYALTY_SOURCES = {"tiktok_shop"}


def _file_loyalty_on_commit(cs):
    pk = cs.pk
    transaction.on_commit(lambda: _file_loyalty(pk))


def _file_loyalty(cs_pk):
    from . import loyalty
    cs = CsOrder.objects.select_related("order", "branch").filter(pk=cs_pk).first()
    if cs is None or cs.order is None or cs.order.status == "cancel":
        return
    if cs.source in NO_LOYALTY_SOURCES:
        return
    reward = cs.crm_reward if isinstance(cs.crm_reward, dict) else None
    reward_ids = [int(reward["id"])] if reward and str(reward.get("id", "")).isdigit() else []
    goods = max(Decimal(cs.order.total or 0) - Decimal(cs.delivery_fee or 0), ZERO)
    loyalty.record_sale(cs.order, reward_ids, amount=goods,
                        amount_before_discount=items_subtotal(cs.items))


def _reverse_loyalty(order_pk, reason):
    from . import loyalty
    order = Order.objects.filter(pk=order_pk).first()
    if order is not None:
        loyalty.reverse_sale(order, note=f"CS: {reason}.")


def verify_reward(cs):
    """Check the order's reward with the CRM and take its terms from there.

    The reward on a draft is whatever the take-order page sent when CS ticked
    it.  Before the customer pays, it must still be waiting to be confirmed
    (the customer redeemed it in the app and nobody has used it since), and
    its value and minimum are re-read from the CRM rather than trusted from
    the page.  Raises :class:`CsOrderError` when it is gone or the CRM cannot
    be asked."""
    from types import SimpleNamespace

    from . import crm, loyalty
    reward = cs.crm_reward if isinstance(cs.crm_reward, dict) else None
    if not reward:
        return cs
    title = reward.get("title") or "the reward"
    try:
        panel = loyalty.member_for_customer(cs.branch, SimpleNamespace(phone=cs.phone))
    except crm.CrmError as exc:
        raise CsOrderError(f"Could not check {title} with the loyalty system ({exc}). "
                           f"Try again, or take the reward off the order.")
    if not panel.get("enabled"):
        raise CsOrderError("Rewards are not available for this order: the CS branch is not "
                           "linked to the loyalty system, or the customer has no phone number.")
    current = next((r for r in panel.get("rewards") or []
                    if r.get("redeemable") and str(r.get("id")) == str(reward.get("id"))), None)
    if current is None:
        raise CsOrderError(f"\u201c{title}\u201d is no longer waiting to be used. The customer has to "
                           f"redeem it in the app again, or take it off the order.")
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        cs.crm_reward = current
        price(cs)
        cs.save(update_fields=["crm_reward", "reward_discount", "goods_total", "total", "updated_at"])
    return cs


def place(cs, staff, *, gateway_ids=None, paid=None):
    """Ring up a paid draft.  Transfer and cash are paid the moment they are
    placed; a Beam order is placed by :func:`record_beam_payment`."""
    if paid is None and cs.payment_method not in BEAM:
        # Transfer and cash are placed by CS, so a reward the customer no
        # longer has can still be caught.  A Beam order was checked when its
        # link was made, and once Beam has the money it is placed regardless.
        cs = verify_reward(cs)
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status != "draft":
            raise CsOrderError(f"{cs.reference} is already {cs.get_status_display().lower()}.")
        if cs.payment_method in BEAM and paid is None:
            if cs.paid_amount <= 0 or cs.paid_amount < cs.total:
                raise CsOrderError("A Beam order is placed when Beam confirms the payment.")
            # Paid by Beam while it could not be placed (see record_beam_payment).
            paid = cs.paid_amount
        if cs.delivery_at is None:
            # Shopster gave an order placed with no time "now", so it still
            # reaches the kitchen slip and the lists.
            cs.delivery_at = timezone.now()
        errors = placing_errors(cs)
        if errors:
            raise CsOrderError(errors)
        _link_customer(cs)
        cs.order = _ring_sale(cs, staff, gateway_ids)
        cs.status = "placed"
        cs.placed_at = timezone.now()
        cs.paid_amount = cs.total if paid is None else paid
        cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
        cs.save()
        _file_loyalty_on_commit(cs)
        return cs


def _kitchen_snapshot(cs):
    """What the kitchen slip is made of, as Shopster's ``take_order`` checked it
    (name, address, phone, note, cart, time, recipient, location): only a
    change here prints the slip again.  Pickup/delivery too, for "(PickUp)"."""
    return (cs.customer_name, cs.address, cs.phone, cs.customer_note,
            json.dumps(cs.items, sort_keys=True, default=str), cs.delivery_at,
            cs.recipient_name, cs.recipient_phone, cs.pickup_branch_id, cs.is_delivery)


def _sale_snapshot(cs):
    """What the rung-up sale is made of; if this is unchanged, so is the bill."""
    return (json.dumps(cs.items, sort_keys=True, default=str), Decimal(cs.delivery_fee or 0),
            Decimal(cs.extra_charge or 0), Decimal(cs.extra_discount or 0),
            Decimal(cs.reward_discount or 0), Decimal(cs.goods_total or 0), Decimal(cs.total or 0),
            cs.payment_method, cs.customer_id, cs.customer_name,
            # Which PEAK receipt files the sale (bravepos.cs_peak): re-ringing
            # voids the old sale, which flags the receipt it was filed on.
            cs.source, sorted(cs.tags or ()))


def sale_elsewhere(cs):
    """A Shopster order imported at go-live and still billed by Shopster
    (its PEAK receipt and CRM points), with no BravePOS sale."""
    return (cs.shopster_order_id is not None and cs.order_id is None
            and not (cs.shopster_billing or {}).get("voided_at"))


def take_over(cs, staff, why):
    """Void what Shopster billed this order with — its PEAK receipt and its CRM
    order — so BravePOS can bill it instead, as Shopster itself did when a
    paid order was edited.  Committed on its own: once Shopster's receipt is
    gone, the order is BravePOS's to bill even if what follows fails (the next
    save rings the sale up).  Raises :class:`CsOrderError`, changing nothing,
    when PEAK will not void the receipt."""
    from . import crm
    from .peak import PeakVoidFailed, void_receipt
    billing = dict(cs.shopster_billing or {})
    if billing.get("unknown"):
        raise CsOrderError(f"Shopster's PEAK receipt for order #{cs.shopster_order_id} was never recorded, so it "
                           f"cannot be voided from here. Check PEAK for it first; an admin can then clear it.")
    code = billing.get("peak_receipt_code")
    if code:
        try:
            void_receipt(code)
        except PeakVoidFailed as exc:
            raise CsOrderError(f"Could not void Shopster's PEAK receipt {code} ({exc}); nothing was changed. "
                               f"Try again, or void it in PEAK first.")
        except Exception as exc:     # noqa: BLE001 — PEAK unreachable: refuse rather than bill twice
            raise CsOrderError(f"PEAK could not be reached to void receipt {code} ({exc}); nothing was changed.")
    if billing.get("crm_order_id"):
        try:
            crm.void_order(int(billing["crm_order_id"]), note=f"CS {cs.reference}: {why} in BravePOS.")
        except Exception as exc:     # noqa: BLE001 — never block on the CRM; say so for a person to fix
            billing["crm_void_failed"] = str(exc)[:300]
            logger.warning("CS %s: Shopster's CRM order %s not voided: %s",
                           cs.reference, billing["crm_order_id"], exc)
    billing["voided_at"] = timezone.now().isoformat()
    billing["voided_by"] = getattr(staff, "name", "") or ""
    CsOrder.objects.filter(pk=cs.pk).update(shopster_billing=billing)
    cs.shopster_billing = billing
    return cs


def edit_placed(cs, data, staff):
    """Change a paid order: void its sale and ring up the corrected one.  A
    higher price leaves the difference outstanding; the kitchen gets a new slip.

    An order imported from Shopster keeps Shopster's bill until its bill
    changes; then Shopster's PEAK receipt and CRM order are voided first
    (:func:`take_over`) and it is rung up here like any other."""
    probe = CsOrder.objects.get(pk=cs.pk)
    if probe.status != "placed":
        raise CsOrderError(f"Only a placed order is edited; {probe.reference} is "
                           f"{probe.get_status_display().lower()}.")
    if (any(l.get("status") == "paid" for l in probe.beam_links or [])
            and data.get("payment_method", probe.payment_method) != probe.payment_method):
        raise CsOrderError(f"{probe.reference} was paid through Beam "
                           f"({probe.get_payment_method_display()}); its payment method stays.")
    if sale_elsewhere(probe):
        before = _sale_snapshot(probe)
        _apply(probe, data)
        if _sale_snapshot(probe) != before:
            errors = placing_errors(probe)
            if errors:
                raise CsOrderError(errors)
            take_over(probe, staff, "edited")
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status != "placed":
            raise CsOrderError(f"Only a placed order is edited; {cs.reference} is "
                               f"{cs.get_status_display().lower()}.")
        before, kitchen_before = _sale_snapshot(cs), _kitchen_snapshot(cs)
        pin_before = (cs.lat, cs.lng, cs.vehicle)
        _apply(cs, data)
        distance.refresh(cs, pin_before)
        if cs.delivery_at is None:
            cs.delivery_at = timezone.now()
        # Only what the kitchen slip shows prints it again (Shopster's rule).
        kitchen_changed = _kitchen_snapshot(cs) != kitchen_before
        reprint = cs.needs_reprint or (cs.printed_at is not None and kitchen_changed)
        if kitchen_changed:
            # A slip being printed right now shows the old order: let go of
            # its claim (see confirm_slip_printed).
            cs.print_claimed_at = None
        if sale_elsewhere(cs):
            # Only delivery details, driver or notes changed (a bill change
            # was taken over above): Shopster's bill still stands.
            cs.needs_reprint = reprint
            cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
            cs.save()
            return cs
        errors = placing_errors(cs)
        if errors:
            raise CsOrderError(errors)
        _link_customer(cs)
        price(cs)
        old = cs.order
        # Only re-ring when the sale itself would differ.  Moving the time, the
        # address, the driver or a note leaves the bill (and PEAK) alone.  An
        # order with no sale yet (taken over from Shopster) is rung up now.
        if old is None or _sale_snapshot(cs) != before:
            if old is not None:
                _void_sale(old, staff, f"{cs.reference} edited")
                cs.sale_history = list(cs.sale_history or []) + [old.order_number]
            cs.order = _ring_sale(cs, staff)
            if old is not None:
                # The corrected bill keeps the day the customer paid (owner,
                # 2026-12-16; as Shopster re-issued its receipt on the order's
                # own date): the sale stays in that day's sales and PEAK
                # receipt, which the void above flagged to be re-issued.
                Order.objects.filter(pk=cs.order.pk).update(created_at=old.created_at,
                                                            created_time=old.created_time)
                cs.order.refresh_from_db(fields=["created_at", "created_time"])
            _file_loyalty_on_commit(cs)
        cs.needs_reprint = reprint
        cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
        cs.save()
    return retire_stale_links(cs)


def assign_driver(order_ids, driver, staff):
    """Give ``driver`` (or nobody, if None) to several delivery orders at once.
    Only the driver changes: no sale is touched.  Returns ``(assigned,
    skipped)``: the references done and, for the rest, why not."""
    if driver is not None and not driver.active:
        raise CsOrderError(f"{driver.name} is switched off.")
    assigned, skipped = [], []
    with transaction.atomic():
        for cs in CsOrder.objects.select_for_update().filter(pk__in=list(order_ids)).order_by("reference"):
            if cs.status == "cancelled":
                skipped.append(f"{cs.reference} is cancelled")
            elif not cs.is_delivery:
                skipped.append(f"{cs.reference} is a pickup")
            else:
                cs.driver = driver
                cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
                cs.save(update_fields=["driver", "updated_by_name", "updated_at"])
                assigned.append(cs.reference)
    return assigned, skipped


def set_delivery_status(order_id, status, staff):
    """Where a delivery is on the road (owner, 2026-12-15): On going, Picked
    up or Completed, or "" to clear it.  Logistics sets it from the orders
    list.  Separate from ``status``: nothing is placed, fulfilled or cancelled,
    and no sale is touched.  Deliveries only, never a cancelled order."""
    if status not in dict(CsOrder.DELIVERY_STATUS_CHOICES) and status != "":
        raise CsOrderError("Unknown delivery status.")
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=order_id)
        if not cs.is_delivery:
            raise CsOrderError(f"{cs.reference} is a pickup: it has no delivery status.")
        if cs.status == "cancelled":
            raise CsOrderError(f"{cs.reference} is cancelled.")
        if cs.delivery_status != status:
            cs.delivery_status = status
            cs.delivery_status_at = timezone.now() if status else None
            cs.delivery_status_by = (getattr(staff, "name", "") or "")[:120] if status else ""
            cs.save(update_fields=["delivery_status", "delivery_status_at", "delivery_status_by", "updated_at"])
    return cs


def cancel(cs, staff):
    if sale_elsewhere(CsOrder.objects.get(pk=cs.pk)):
        # Shopster billed it: its PEAK receipt and points go with it.  The
        # customer's refund is still made by hand, as for any cancel.
        take_over(CsOrder.objects.get(pk=cs.pk), staff, "cancelled")
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status == "cancelled":
            return cs
        if cs.order is not None:
            cs.order = _void_sale(cs.order, staff, f"{cs.reference} cancelled")
        cs.status = "cancelled"
        cs.cancelled_at = timezone.now()
        cs.cancelled_by = getattr(staff, "name", "") or ""
        cs.needs_reprint = cs.printed_at is not None
        cs.print_claimed_at = None
        cs.save()
    # A link the customer still has must not take money for a cancelled order.
    return _disable_open_links(cs)


def _stale_link(cs, link):
    """An open link that no longer asks for what the order owes, or no longer
    in the way it is paid: paying it would part-pay, overpay, or pay twice."""
    if cs.status not in ("draft", "placed") or cs.payment_method not in BEAM:
        return True
    if link.get("method") and link["method"] != cs.payment_method:
        return True
    try:
        return Decimal(str(link.get("amount"))) != cs.outstanding
    except (InvalidOperation, TypeError):
        return True


def retire_stale_links(cs):
    """After a save: switch off the open links `_stale_link` finds, so only a
    link for the current amount can be paid (Shopster replaced its links when
    the total or the card/QR choice changed).  CS makes a new one."""
    if any(l.get("status") == "active" and _stale_link(cs, l) for l in cs.beam_links or []):
        return _disable_open_links(cs, only=lambda link: _stale_link(cs, link))
    return cs


def _disable_open_links(cs, only=None):
    """Switch off every Beam link still open on ``cs`` (or those ``only``
    picks).  One Beam will not switch off is noted on the link
    ("disable_failed") and logged, so CS can tell the customer not to pay it."""
    from .gateways import GatewayConfigError, GatewayError, beam_disable_link
    links = list(cs.beam_links or [])
    if not any(l.get("status") == "active" for l in links):
        return cs
    for link in links:
        if link.get("status") != "active" or (only is not None and not only(link)):
            continue
        try:
            beam_disable_link(link["id"], branch=cs.branch)
            link["status"] = "disabled"
        except (GatewayError, GatewayConfigError) as exc:
            link["disable_failed"] = str(exc)[:200]
            logger.warning("CS %s: Beam link %s could not be switched off: %s", cs.reference, link.get("id"), exc)
    CsOrder.objects.filter(pk=cs.pk).update(beam_links=links)
    cs.beam_links = links
    return cs


def fulfil(cs, staff):
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status != "placed":
            raise CsOrderError(f"Only a placed order is fulfilled; {cs.reference} is "
                               f"{cs.get_status_display().lower()}.")
        cs.status = "fulfilled"
        cs.fulfilled_at = timezone.now()
        cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
        cs.save()
        return cs


def record_beam_payment(cs, amount, *, charge_id="", link_id="", staff=None):
    """Beam says ``amount`` was paid on one of this order's links.

    It is added to what the order has been paid.  A draft is placed once that
    covers its total (a part payment is kept, not lost, and the order stays a
    draft); on a placed order it settles the outstanding top-up."""
    amount = _money(amount)
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        cs.paid_amount += amount
        cs.save(update_fields=["paid_amount", "updated_at"])
        if cs.status == "draft" and cs.paid_amount >= cs.total:
            try:
                return place(cs, staff, paid=cs.paid_amount,
                             gateway_ids={"beam_charge_id": charge_id, "beam_link_id": link_id})
            except CsOrderError as exc:
                # The money is in; it is recorded whatever happens.  The draft
                # waits for CS to fix it and press Place (paid drafts may).
                logger.warning("CS %s paid by Beam but not placed: %s", cs.reference, exc)
        return cs


# ── Beam links ──────────────────────────────────────────────────────────────
def create_beam_link(cs, staff):
    """A Beam link for what the customer owes: the whole order while it is a
    draft (older unpaid links are switched off, so only the current total can
    be paid), or the outstanding top-up once it is placed."""
    from .gateways import GatewayConfigError, GatewayError, beam_create_link, beam_disable_link
    sync_beam_links(cs, staff)
    cs = CsOrder.objects.get(pk=cs.pk)
    if cs.payment_method not in BEAM:
        raise CsOrderError("The payment method is not Beam.")
    if cs.status not in ("draft", "placed"):
        raise CsOrderError(f"{cs.reference} is {cs.get_status_display().lower()}.")
    if cs.status == "draft":
        # Paying the link places the order with no one watching, so it has to
        # be placeable now: a payment that cannot place would never be recorded.
        cs = verify_reward(cs)
        errors = placing_errors(cs)
        if errors:
            raise CsOrderError(errors)
    amount = cs.outstanding
    if amount <= 0:
        raise CsOrderError("Nothing is owed on this order.")
    links = list(cs.beam_links or [])
    if cs.status == "draft":
        for link in links:
            if link.get("status") == "active":
                try:
                    beam_disable_link(link["id"], branch=cs.branch)
                    link["status"] = "disabled"
                except (GatewayError, GatewayConfigError) as exc:
                    logger.warning("CS %s: could not disable Beam link %s: %s",
                                   cs.reference, link.get("id"), exc)
    try:
        made = beam_create_link(amount, cs.reference, "card" if cs.payment_method == "beam_card" else "qr",
                                description=f"Rolling Pinn order {cs.reference}", branch=cs.branch)
    except (GatewayError, GatewayConfigError) as exc:
        raise CsOrderError(f"No Beam link: {exc}")
    links.append({"id": made["link_id"], "url": made["payment_uri"], "amount": str(amount),
                  "method": cs.payment_method, "kind": "full" if cs.status == "draft" else "topup",
                  "status": "active", "created_at": timezone.now().isoformat(),
                  "created_by": getattr(staff, "name", "") or ""})
    CsOrder.objects.filter(pk=cs.pk).update(beam_links=links)
    cs.beam_links = links
    return links[-1]


def sync_beam_links(cs, staff=None):
    """Ask Beam about every link still open and record what was paid, once.
    Returns the order as it now stands.  Safe to run from the page and the
    sweeper at the same time: the order row is locked while it runs."""
    from .gateways import GatewayConfigError, GatewayError, beam_get_link
    paid = []
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        links = list(cs.beam_links or [])
        changed = False
        for link in links:
            if link.get("status") not in ("active", "disabled") or link.get("recorded"):
                continue
            try:
                state = beam_get_link(link["id"], branch=cs.branch)
            except (GatewayError, GatewayConfigError) as exc:
                logger.warning("CS %s: Beam link %s not checked: %s", cs.reference, link.get("id"), exc)
                continue
            if state["status"] == "successful":
                link.update(status="paid", recorded=True, charge_id=state.get("charge_id", ""),
                            paid_amount=str(state["amount"]))
                paid.append(link)
                changed = True
            elif state["status"] == "failed" and link["status"] == "active":
                link["status"] = "closed"
                changed = True
        if changed:
            cs.beam_links = links
            cs.save(update_fields=["beam_links", "updated_at"])
        for link in paid:
            cs = record_beam_payment(cs, Decimal(link["paid_amount"]), charge_id=link["charge_id"],
                                     link_id=link["id"], staff=staff)
            transaction.on_commit(lambda pk=cs.pk, paid_link=dict(link): beam_payment_card(pk, paid_link))
    return CsOrder.objects.get(pk=cs.pk)


def beam_payment_card(cs_id, link):
    """Shopster's "Payment made by …" SeaTalk card for a CS order's paid Beam
    link (owner, 2026-12-15): title, amount, and buttons to the payment in
    Beam Lighthouse and to the link itself.  Sent once per link — the link is
    recorded paid in the same step — and never in the way of the payment."""
    from .gateways import resolve_payment_config
    cs = CsOrder.objects.select_related("branch").filter(pk=cs_id).first()
    if cs is None:
        return None
    merchant = resolve_payment_config(cs.branch).beam_merchant_id
    lighthouse = (f"https://lighthouse.beamcheckout.com/merchant/{merchant}/single-links/{link['id']}/overview"
                  if merchant and link.get("id") else "")
    description = (f"Amount: THB {Decimal(str(link.get('paid_amount') or link.get('amount') or 0)):,.2f}\n"
                   f"Order: {cs.reference} · {cs.customer_name or '-'}"
                   + (f" · {cs.phone}" if cs.phone else "")
                   + f"\nMethod: {'Beam card' if link.get('method') == 'beam_card' else 'Beam QR'}")
    message = seatalk.card(f"Payment made by Rolling Pinn order {cs.reference}", description,
                           [("Open in Beam Lighthouse", lighthouse), ("Open payment link", link.get("url") or "")])
    return seatalk.send_group_message_async(seatalk.group_for(cs.branch, seatalk.cs_payment_group_id()), message)


# ── The transfer QR the customer opens ──────────────────────────────────────
QR_SALT = "cs-transfer-qr"


def transfer_qr_url(cs):
    """A public link to a PromptPay QR for what this order owes.  Signed, so
    references cannot be walked to see other orders' amounts."""
    from django.conf import settings
    from django.core import signing
    base = settings.BRAVEPOS.get("PUBLIC_BASE_URL", "https://pos.rollingpinn.com")
    return f"{base}/cs/pay/{signing.dumps(cs.reference, salt=QR_SALT)}/qr.png"


def order_for_qr_token(token):
    from django.core import signing
    try:
        reference = signing.loads(token, salt=QR_SALT)
    except signing.BadSignature:
        return None
    return CsOrder.objects.filter(reference=reference).first()


# ── Delivery quote ──────────────────────────────────────────────────────────
def delivery_quote(lat, lng, vehicle):
    """``{"quote", "fee"}``: Lalamove's price and the fee CS charges for it.
    Temperature Controlled is not a Lalamove delivery: no quote, its fixed fee."""
    from . import lalamove
    if vehicle == "temp":
        return {"quote": None, "fee": CsOrder.TEMP_CONTROLLED_FEE}
    try:
        quoted = lalamove.quote(lat, lng, vehicle)
    except lalamove.LalamoveError as exc:
        raise CsOrderError(str(exc))
    return {"quote": quoted, "fee": lalamove.delivery_fee(quoted)}


# ── Who is this customer ────────────────────────────────────────────────────
def lookup_customer(phone):
    """What the take-order page shows for a phone: the customer book entry,
    addresses earlier CS orders went to, and their CRM points and rewards."""
    from types import SimpleNamespace

    from . import crm, loyalty
    e164 = customers.to_e164(phone)
    if not e164:
        raise CsOrderError("Type a phone number.")
    customer = Customer.objects.filter(phone=e164).first()
    seen, addresses = set(), []
    for row in (CsOrder.objects.filter(phone=e164, is_delivery=True).exclude(address="")
                .order_by("-created_at").values("address", "address_info", "lat", "lng",
                                                 "recipient_name", "recipient_phone")[:20]):
        key = row["address"].strip().lower()
        if key in seen:
            continue
        seen.add(key)
        addresses.append({k: (str(v) if v is not None else None) for k, v in row.items()})
        if len(addresses) == 5:
            break
    try:
        crm_panel = loyalty.member_for_customer(
            cs_branch(), SimpleNamespace(phone=e164, name=customer.name if customer else ""))
    except (crm.CrmError, CsOrderError) as exc:
        crm_panel = {"enabled": False, "error": str(exc)}
    return {
        "phone": e164,
        "customer": ({"id": str(customer.id), "name": customer.name,
                      "gender": getattr(customer, "gender", "")} if customer else None),
        "addresses": addresses,
        "crm": crm_panel,
    }


def add_slip(cs, fileobj, staff, kind="payment"):
    """Keep a photo with the order: a transfer slip (``payment``) or a photo for
    the kitchen (``reference``).  Raises ``images.InvalidImage`` for anything
    that is not a readable image."""
    from . import images
    if kind not in dict(CsSlip.KIND_CHOICES):
        raise CsOrderError(f"Unknown photo kind {kind!r}.")
    if kind == "reference" and cs.status not in ("draft", "placed"):
        raise CsOrderError(f"{cs.reference} is {cs.get_status_display().lower()}.")
    data, width, height = images.compress_attachment(fileobj)
    slip = CsSlip.objects.create(cs_order=cs, kind=kind, data=data, width=width, height=height,
                                 uploaded_by_name=getattr(staff, "name", "") or "")
    if kind == "reference":
        _reference_changed(cs)
    return slip


def remove_reference(cs, slip_id):
    """Take a reference photo off the order (the wrong one was attached).
    Transfer slips stay: they are the proof of payment."""
    if cs.status not in ("draft", "placed"):
        raise CsOrderError(f"{cs.reference} is {cs.get_status_display().lower()}.")
    if not CsSlip.objects.filter(pk=slip_id, cs_order=cs, kind="reference").delete()[0]:
        raise CsOrderError("That photo is not one of this order's reference photos.")
    _reference_changed(cs)


def _reference_changed(cs):
    """The slip says "Reference File: Attached": a printed one goes out again."""
    if cs.status != "placed":
        return
    rows = CsOrder.objects.filter(pk=cs.pk)
    rows.filter(printed_at__isnull=False).update(needs_reprint=True, print_claimed_at=None)
    rows.filter(printed_at__isnull=True).update(print_claimed_at=None)


# ── The summary CS pastes into the chat ─────────────────────────────────────
# Shopster's wording.  Where Shopster had no Thai, the Thai summary keeps the
# English label, as it always has.
LABELS = {
    "en": {"order": "Order", "date": "Date", "address": "Address", "address_info": "Address Info",
           "name": "Name", "tel": "Tel", "recipient": "Recipient Name", "comments": "Comments",
           "total_products": "Total Products", "products": "Products Cost", "shipping": "Shipping Cost",
           "discount": "Discount", "charge": "Additional Charges", "card_fee": "Processing Fee",
           "total": "Total Cost", "paid": "Paid", "due": "Amount due", "link": "Payment Link",
           "qr": "Payment QR", "transfer": "Please transfer", "to": "To",
           "account": "Account Number", "pickup": "Pickup at",
           "note": "** Please note that the delivery address as well as time cannot be edited 24 hours "
                   "prior to the delivery time, since our new delivery system is booking drivers in "
                   "advance to ensure that we can get your sweets delivered as punctual as possible."},
    "th": {"order": "Order", "date": "Date", "address": "ที่อยู่", "address_info": "Address Info",
           "name": "ชื่อ", "tel": "โทร", "recipient": "ชื่อผู้รับ", "comments": "โน๊ตถึงร้าน",
           "total_products": "สินค้าทั้งหมด", "products": "ราคาสินค้า", "shipping": "ค่าส่ง",
           "discount": "ส่วนลด", "charge": "Additional Charges", "card_fee": "Processing Fee",
           "total": "ยอดที่ชำระ", "paid": "ชำระแล้ว", "due": "ยอดค้างชำระ", "link": "Payment Link",
           "qr": "การชำระเงิน คิวอาร์", "transfer": "Please transfer", "to": "To",
           "account": "Account Number", "pickup": "รับที่",
           "note": "** โปรดทราบว่า ทางเราไม่สามารถแก้ไขที่อยู่จัดส่งและเวลาจัดส่งได้ภายใน 24 ชั่วโมงก่อน"
                   "เวลาทำการจัดส่งสินค้า เนื่องจากระบบการจัดส่งของเรา จะทำการวางแผนการเดินทาง "
                   "และจองพนักงานขับรถล่วงหน้า เพื่อให้มั่นใจว่าสินค้าของคุณจะถูกจัดส่งได้ถูกต้องและตรงเวลา"},
}
DAYS = {"en": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
        "th": ["วันจันทร์", "วันอังคาร", "วันพุธ", "วันพฤหัสบดี", "วันศุกร์", "วันเสาร์", "วันอาทิตย์"]}


def _baht(amount):
    amount = Decimal(amount)
    return f"฿ {amount:,.0f}" if amount == amount.to_integral() else f"฿ {amount:,.2f}"


def summary(cs, lang="th"):
    """The order as CS sends it to the customer, in Thai or English."""
    from django.conf import settings
    t = LABELS[lang]
    out = [f"{t['order']} #{cs.reference}"]
    if cs.delivery_at:
        start = timezone.localtime(cs.delivery_at)
        end = start + timezone.timedelta(hours=1)
        out.append(f"{t['date']}: *{start:%d/%m/%Y %H:%M} - {end:%H:%M}* ({DAYS[lang][start.weekday()]})")
    if cs.is_delivery:
        out.append(f"{t['address']}: {cs.address}")
        if cs.address_info:
            out.append(f"{t['address_info']}: {cs.address_info}")
    elif cs.pickup_branch:
        place_text = cs.pickup_branch.address or cs.pickup_branch.name
        out.append(f"{t['pickup']}: {cs.pickup_branch.name}"
                   + (f" ({place_text})" if place_text != cs.pickup_branch.name else ""))
    out.append("")
    out.append(" ".join(x for x in (f"{t['name']}: {cs.customer_name}" if cs.customer_name else "",
                                    f"{t['tel']}: {cs.phone}" if cs.phone else "") if x))
    if cs.is_delivery and (cs.recipient_name or cs.recipient_phone):
        out.append(" ".join(x for x in (f"{t['recipient']}: {cs.recipient_name}" if cs.recipient_name else "",
                                        f"{t['tel']}: {cs.recipient_phone}" if cs.recipient_phone else "") if x))
    out.append("")
    count = 0
    for it in cs.items:
        out.append(f"• {it['qty']}x - {it['name']}")
        for a in it.get("add_ons") or []:
            out.append(f"    + {a['name']}")
        count += it["qty"]
    out.append("")
    out.append(f"{t['total_products']}: {count}")
    out.append("")
    if cs.customer_note:
        out += [f"{t['comments']}:", cs.customer_note, ""]
    if "marketing" not in (cs.tags or []):
        out.append(f"{t['products']}: {_baht(items_subtotal(cs.items))}")
        if cs.delivery_fee:
            out.append(f"{t['shipping']}: {_baht(cs.delivery_fee)}")
        discount = cs.extra_discount + cs.reward_discount
        if discount:
            out.append(f"{t['discount']}: - {_baht(discount)}")
        if cs.extra_charge:
            out.append(f"{cs.extra_charge_reason or t['charge']}: {_baht(cs.extra_charge)}")
        if cs.total != cs.goods_total:
            out.append(f"{t['card_fee']}: {_baht(cs.total - cs.goods_total)}")
        out.append(f"{t['total']}: {_baht(cs.total)}")
        due = cs.outstanding
        if cs.paid_amount and due:
            out.append(f"{t['paid']}: {_baht(cs.paid_amount)}")
            out.append(f"{t['due']}: {_baht(due)}")
        if due and cs.payment_method in BEAM:
            active = [l for l in cs.beam_links or [] if l.get("status") == "active"]
            if active:
                out += ["", f"{t['link']}: {active[-1]['url']}"]
        elif due and cs.payment_method == "transfer":
            out += ["", f"{t['qr']}: {transfer_qr_url(cs)}", "",
                    f"{t['transfer']} {_baht(due)} {t['to']} {settings.CS_BANK_ACCOUNT_NAME}",
                    f"{settings.CS_BANK_NAME} {t['account']}: {settings.CS_BANK_ACCOUNT_NUMBER}"]
    out += ["", t["note"]]
    return "\n".join(out)


# ── The logistics summary (what the Google Calendar event showed) ────────────
def logistics_summary(cs, order_link=True):
    """Everything logistics used to read in Shopster's Google Calendar event,
    now that the calendar is not used (owner, 2026-12-14): its title line,
    time slot and address, then the description — order and marketplace
    numbers, buyer, tax ID, recipient, items, address info, comments and
    prices — plus what the event's colour and "View in Shopster" link stood
    for: the driver, a map link to the pin, payment, and a link to the order.
    The shipping distance and duration are Shopster's (bravepos.distance).
    Returns ``{"title", "text", "bold_lines"}``: ``bold_lines`` are the
    line numbers (from 0) the dialog shows in bold, the customer's comments
    (owner, 2026-12-15); copied text stays plain."""
    from django.conf import settings as dj_settings
    tags = [TAGS.get(t, t) for t in cs.tags or []]
    source = SOURCES.get(cs.source, (cs.source or "",))[0]
    head = []
    if source:
        head.append(f"({source}{' ' + cs.source_name if cs.source_name else ''})")
    if cs.is_delivery:
        # As Shopster's get_transport: the driver once given, else the vehicle.
        head.append(f"({cs.driver.name if cs.driver else cs.get_vehicle_display()})")
    head += [f"({t})" for t in tags]
    who = cs.recipient_name if cs.is_delivery and cs.recipient_name else cs.customer_name
    title = " ".join(head + [who or "-"])
    if not cs.is_delivery and cs.pickup_branch:
        title += f" -- Pick up from {cs.pickup_branch.name}"
    title += f" #{cs.reference}"

    out = []
    if cs.delivery_at:
        start = timezone.localtime(cs.delivery_at)
        end = start + timezone.timedelta(hours=1)
        out.append(f"When: {DAYS['en'][start.weekday()]} {start:%d/%m/%Y %H:%M} - {end:%H:%M}")
    else:
        out.append("When: no time set")
    if cs.is_delivery:
        out.append(f"Address: {cs.address or '-'}")
    out.append("")
    numbers = [f"#{cs.reference}"]
    if cs.order_id and cs.order:
        numbers.append(f"Bill {cs.order.order_number}")
    if cs.shopster_order_id:
        numbers.append(f"Shopster #{cs.shopster_order_id}")
    out.append(" · ".join(numbers))
    if cs.channel_order_id:
        out.append(f"{source or 'Marketplace'} order number: #{cs.channel_order_id}")
    out.append(f"Name: {cs.customer_name or '-'}")
    out.append(f"Tel: {cs.phone or '-'}")
    tax_id = (cs.tax_invoice or {}).get("tax_id") if isinstance(cs.tax_invoice, dict) else ""
    if tax_id:
        out.append(f"Tax ID: {tax_id}")
    if cs.is_delivery and (cs.recipient_name or cs.recipient_phone):
        out.append(f"Recipient Name: {cs.recipient_name or '-'} Tel: {cs.recipient_phone or '-'}")
    out.append("")
    count = 0
    for it in cs.items or []:
        out.append(f"\u2022 {it['qty']}x - {it['name']}")
        for a in it.get("add_ons") or []:
            out.append(f"    + {a['name']}")
        count += it["qty"]
    out += ["", f"TOTAL PRODUCTS: {count}", ""]
    if cs.is_delivery:
        if cs.address_info:
            out.append(f"Address Info: {cs.address_info}")
        if cs.shipping_distance is not None:
            out.append(f"Shipping distance: {cs.shipping_distance / 1000:g}km")
        if cs.shipping_duration is not None:
            out.append(f"Shipping duration: {cs.shipping_duration} min (driving + buffer)")
        if cs.lat is not None and cs.lng is not None:
            out.append(f"Map: https://www.google.com/maps/search/?api=1&query={cs.lat},{cs.lng}")
        out.append(f"Driver: {cs.driver.name if cs.driver else 'not given yet'}")
        if cs.delivery_status:
            at = timezone.localtime(cs.delivery_status_at) if cs.delivery_status_at else None
            out.append(f"Delivery status: {cs.get_delivery_status_display()}"
                       + (f" · {at:%d/%m %H:%M}" if at else "")
                       + (f" by {cs.delivery_status_by}" if cs.delivery_status_by else ""))
        else:
            out.append("Delivery status: not set")
    bold = set()   # entries of ``out`` shown in bold
    if cs.customer_note:
        bold.add(len(out))
        out.append("Comments:\n" + cs.customer_note)
    if cs.internal_note:
        out += ["Internal note:", cs.internal_note]
    base = dj_settings.BRAVEPOS.get("PUBLIC_BASE_URL", "https://pos.rollingpinn.com")
    # Each reference photo as a plain link (owner, 2026-12-15): Shopster's own
    # link for an imported one, else BravePOS's photo address (signed in).
    references = list(cs.slips.filter(kind="reference").order_by("created_at")) if cs.pk else []
    if references:
        out.append("Reference photos:")
        out += [s.url or f"{base}/backoffice/cs/api/orders/{cs.id}/slips/{s.id}.jpg" for s in references]
    out.append("")
    out.append(f"Products Cost: {_baht(items_subtotal(cs.items or []))}")
    out.append(f"Shipping Cost: {_baht(cs.delivery_fee or 0)}")
    out.append(f"Discount: - {_baht((cs.extra_discount or 0) + (cs.reward_discount or 0))}")
    if cs.extra_charge:
        out.append(f"{cs.extra_charge_reason or 'Additional Charges'}: {_baht(cs.extra_charge)}")
    tax = Decimal(str(get_shop_settings().tax_percent or 0))
    total = Decimal(cs.total or 0)
    if tax:
        pre_vat = (total / (1 + tax / 100)).quantize(Decimal("0.01"))
        out.append(f"Pre-VAT Total: {_baht(pre_vat)}")
        out.append(f"VAT: {_baht(total - pre_vat)}")
    if cs.total != cs.goods_total:
        out.append(f"Processing Fee: {_baht(cs.total - cs.goods_total)}")
    out.append(f"Total Cost: {_baht(total)}")
    paid = f"paid {_baht(cs.paid_amount)}" if cs.paid_amount else "not paid yet"
    out.append(f"Payment: {cs.get_payment_method_display()}, {paid}"
               + (f", {_baht(cs.outstanding)} still owed" if cs.status == "placed" and cs.outstanding else ""))
    out.append(f"Status: {cs.get_status_display()}" + (f" · taken by {cs.created_by_name}" if cs.created_by_name else ""))
    if order_link:   # an account without the take-order page gets no dead link
        out += ["", f"Open the order: {base}/backoffice/cs/take-order/{cs.id}"]
    # Any entry (an address, a note) may span lines: count them to number
    # the bold ones.
    bold_lines, n = [], 0
    for i, entry in enumerate(out):
        lines = entry.count("\n") + 1
        if i in bold:
            bold_lines += range(n, n + lines)
        n += lines
    return {"title": title, "text": "\n".join(out), "bold_lines": bold_lines}


# ── Kitchen slips ───────────────────────────────────────────────────────────
# A CS order's slip prints on the till app signed in to the CS branch, the way
# self-order receipts do (bravepos.views.self_orders_pending): the tablet polls,
# the server claims each slip it hands over with a conditional UPDATE, and the
# claim is the acknowledgement — a dropped connection loses a slip (CS can ask
# for it again) rather than printing two.
#
# What is due:
#   * a placed order whose delivery/pickup time is within SLIP_LEAD_HOURS and
#     that has not printed yet;
#   * a printed order that was edited since, or that CS asked to print again
#     (``needs_reprint``), marked REPRINT;
#   * a printed order that was cancelled since, marked CANCELLED, so the
#     kitchen stops making it.
# A draft never prints: it is not an order until it is paid.
SLIP_LEAD_HOURS = 48


# How long a slip handed to a tablet that confirms its prints waits for that
# confirmation before it is handed out again (the printer was off, the reply
# was lost, the app was killed mid-print).
SLIP_CONFIRM_HOLD = datetime.timedelta(minutes=3)


def _due_slips_q(now):
    from django.db.models import Q
    soon = now + datetime.timedelta(hours=SLIP_LEAD_HOURS)
    first_print = Q(status="placed", printed_at__isnull=True, delivery_at__lte=soon)
    reprint = Q(status__in=("placed", "cancelled"), needs_reprint=True, printed_at__isnull=False)
    free = Q(print_claimed_at__isnull=True) | Q(print_claimed_at__lt=now - SLIP_CONFIRM_HOLD)
    return (first_print | reprint) & free


def claim_due_slips(branch, claimant, now=None, confirm=False):
    """Claim and return the CS orders whose slip this tablet should print now.

    ``confirm`` (the Android background printer): the slip is only held for
    this tablet; it counts as printed when the tablet confirms it
    (:func:`confirm_slip_printed`), and one not confirmed within
    ``SLIP_CONFIRM_HOLD`` is handed out again, so a lost reply, a printer that
    is off or an app killed mid-print never loses a slip.  Each slip carries
    its ``claim`` token for the confirmation.

    Without it (older app builds) the claiming UPDATE also marks the slip
    printed, as before."""
    if branch is None or not branch.is_cs:
        return []
    now = now or timezone.now()
    ids = list(CsOrder.objects.filter(_due_slips_q(now), branch=branch)
               .order_by("delivery_at").values_list("id", flat=True))
    won = []
    for pk in ids:
        row = CsOrder.objects.filter(pk=pk).values("status", "printed_at").first()
        if row is None:
            continue
        # "reprint" covers both an edit and CS asking again: either way this
        # slip replaces the one the kitchen already has.
        kind = ("cancelled" if row["status"] == "cancelled"
                else "reprint" if row["printed_at"] is not None else "new")
        # Only one tablet can flip the row: rowcount decides who prints it.
        fields = {"print_claimed_at": now, "print_claimed_by": str(claimant)[:64]}
        if not confirm:
            fields.update(printed_at=now, needs_reprint=False)
        if CsOrder.objects.filter(_due_slips_q(now), pk=pk).update(**fields):
            won.append((pk, kind))
    orders = CsOrder.objects.select_related("pickup_branch", "driver").in_bulk([pk for pk, _ in won])
    out = []
    for pk, kind in won:
        if pk in orders:
            data = slip(orders[pk], kind)
            if confirm:
                data["claim"] = now.isoformat()
            out.append(data)
    return out


def confirm_slip_printed(branch, order_id, claim):
    """The tablet printed the slip it was handed under ``claim``.

    Returns ``"printed"``.  If the order changed after it was handed out (an
    edit or a cancel let go of the claim), the kitchen holds the old slip: it
    is marked printed and a REPRINT becomes due (``"reprint"``).  A
    confirmation for a claim already handed to someone else changes nothing
    but the first-print time (``"superseded"``)."""
    from django.utils.dateparse import parse_datetime
    if branch is None or not branch.is_cs:
        raise CsOrderError("Only the CS branch prints CS slips.")
    claimed = parse_datetime(str(claim or ""))
    if claimed is None:
        raise CsOrderError("The claim is missing.")
    rows = CsOrder.objects.filter(pk=order_id, branch=branch)
    if not rows.exists():
        raise CsOrderError("No such CS order at this branch.")
    now = timezone.now()
    if rows.filter(print_claimed_at=claimed).update(printed_at=now, needs_reprint=False, print_claimed_at=None):
        return "printed"
    if rows.filter(print_claimed_at__isnull=True, printed_at__isnull=True).update(printed_at=now, needs_reprint=True):
        return "reprint"
    rows.filter(printed_at__isnull=True).update(printed_at=now)
    return "superseded"


def _slip_phone(phone):
    """Shopster's slip shows Thai numbers the local way: +66812345678 → 0812345678."""
    phone = (phone or "").strip()
    return "0" + phone[3:] if phone.startswith("+66") else (phone or "-")


def _add_on_groups(cs):
    """``{(product_id, add_on_id): group name}`` for the slip's "--- Size: 2 lb" lines."""
    add_on_ids = {a.get("add_on_id") for it in cs.items or [] for a in it.get("add_ons") or [] if a.get("add_on_id")}
    if not add_on_ids:
        return {}
    groups = {}
    for cat in AddOnCategory.objects.filter(add_ons__id__in=add_on_ids).prefetch_related("add_ons", "products").distinct():
        product_ids = {str(p) for p in cat.products.values_list("id", flat=True)}
        for add_on in cat.add_ons.all():
            for product_id in product_ids:
                groups.setdefault((product_id, str(add_on.id)), cat.name)
            groups.setdefault((None, str(add_on.id)), cat.name)
    return groups


def slip_lines(cs, kind="new"):
    """The kitchen slip, line for line as Shopster printed it (instamator's
    ``get_data_for_print`` + the POS app's ``PrintOrders``): a stub with the
    buyer and address, a dashed tear line, then the slip itself with the
    date, the items ("• 2x - Cake", "  --- Size: 2 lb"), TOTAL PRODUCTS,
    Comments and the internal note under two rows of stars.  The kitchen has
    read this layout for years, so it is kept as it was (owner, 2026-12-08)."""
    return _slip_layout(cs, kind)[0]


def _slip_layout(cs, kind):
    """``(lines, bold_lines)``: the slip (`slip_lines`) and the entries of it
    printed in bold, the customer's whole comment (owner, 2026-12-15)."""
    order_id = f"({SOURCES.get(cs.source, (cs.source or '-',))[0]}) #{cs.reference}"
    if kind == "cancelled":
        order_id = f"(Cancelled) {order_id}"
    head = [order_id] + ([] if cs.is_delivery else ["(PickUp)"]) + (["((Edited))"] if kind == "reprint" else [])
    name, tel = cs.customer_name or "-", _slip_phone(cs.phone)
    gift = bool(cs.is_delivery and (cs.recipient_name or cs.recipient_phone))
    recipient = [f"Recipient Name: {cs.recipient_name or '-'}",
                 f"Recipient Phone: {_slip_phone(cs.recipient_phone)}"] if gift else []
    address = [f"Address: {cs.address}"] if cs.is_delivery else []
    when = timezone.localtime(cs.delivery_at).strftime("%d/%m/%Y, %H:%M") if cs.delivery_at else "-"

    groups, cart, count = _add_on_groups(cs), [], 0
    for it in cs.items or []:
        qty = int(it.get("qty") or 1)
        count += qty
        cart.append(f"• {qty}x - {it.get('name', '')}")
        for a in it.get("add_ons") or []:
            key = str(a.get("add_on_id") or "")
            group = groups.get((str(it.get("product_id")), key)) or groups.get((None, key)) if key else None
            cart.append(f"  --- {group}: {a.get('name', '')}" if group else f"  --- {a.get('name', '')}")
    references = cs.slips.filter(kind="reference").count() if cs.pk else 0
    if references:
        cart.append(f"  --- Reference File: Attached" + (f" ({references})" if references > 1 else ""))
    if count:
        cart += ["", f"TOTAL PRODUCTS: {count}", ""]

    lines = (head + [f"Buyer Name: {name}", f"Buyer Tel: {tel}"] + recipient + address
             + ["------------------------", "", cs.recipient_name if gift and cs.recipient_name else name]
             + head + [f"Billing Name: {name}", f"Billing Tel: {tel}",
                       f"{'Delivery at' if cs.is_delivery else 'PickUp at'}: {when}"]
             + recipient + address + ["Items:"] + cart)
    bold = []
    if cs.customer_note:
        bold.append(len(lines))
        lines.append(f"Comments:{cs.customer_note}")
    if cs.internal_note:
        lines += ["************************", "************************", cs.internal_note]
    return lines + ["========================"], bold


def slip(cs, kind="new"):
    """What the kitchen slip says, ready to print.  ``lines`` is the slip as
    printed (`slip_lines`) and ``bold_lines`` the entries of it (from 0)
    printed in bold; the other fields are kept for older app builds."""
    lines, bold_lines = _slip_layout(cs, kind)
    when = timezone.localtime(cs.delivery_at) if cs.delivery_at else None
    items = []
    for it in cs.items or []:
        items.append({"name": it.get("name", ""), "qty": int(it.get("qty") or 1)})
        for add_on in it.get("add_ons") or []:
            items.append({"name": add_on.get("name", ""), "qty": int(add_on.get("qty") or 1), "addon": True})
    return {
        "id": str(cs.id),
        "reference": cs.reference,
        "kind": kind,
        "when": when.strftime("%a %d %b %Y  %H:%M") if when else "",
        "is_delivery": cs.is_delivery,
        "pickup_branch": cs.pickup_branch.name if cs.pickup_branch and not cs.is_delivery else "",
        "address": cs.address if cs.is_delivery else "",
        "address_info": cs.address_info if cs.is_delivery else "",
        "recipient": " ".join(x for x in (cs.recipient_name, cs.recipient_phone) if x) if cs.is_delivery else "",
        "driver": cs.driver.name if cs.driver else "",
        "customer": " ".join(x for x in (cs.customer_name, cs.phone) if x),
        "source": SOURCES.get(cs.source, (cs.source,))[0],
        "tags": [TAGS.get(t, t) for t in cs.tags or []],
        "items": items,
        "customer_note": cs.customer_note,
        "internal_note": cs.internal_note,
        "lines": lines,
        "bold_lines": bold_lines,
    }


def slip_for_reprint(branch, order_id):
    """The slip to print again when the CS tablet presses Re-print on a bill.

    The bill is a CS order's sale, or one an edit replaced (``sale_history``).
    It prints exactly as the kitchen got it (CANCELLED for a cancelled order)
    and leaves the print queue alone.  ``None`` when the bill is not a CS
    order's, so the tablet prints the receipt as any other branch would.
    A slip that has not printed yet is refused rather than printed early,
    because the queue would print it again when it is due."""
    if branch is None or not branch.is_cs:
        raise CsOrderError("Only the CS branch prints CS slips.")
    rows = CsOrder.objects.select_related("pickup_branch", "driver").filter(branch=branch)
    cs = rows.filter(order_id=order_id).first()
    if cs is None:
        number = Order.objects.filter(pk=order_id, branch=branch).values_list(
            "order_number", flat=True).first()
        if not number:
            return None
        cs = next((c for c in rows.filter(sale_history__icontains=number)
                   if number in (c.sale_history or [])), None)
        if cs is None:
            return None
    if cs.status not in ("placed", "cancelled"):
        raise CsOrderError(f"{cs.reference} has no kitchen slip.")
    if cs.printed_at is None:
        raise CsOrderError(f"{cs.reference}'s slip has not printed yet; it prints "
                           f"{SLIP_LEAD_HOURS} hours before the delivery time.")
    return slip(cs, "cancelled" if cs.status == "cancelled" else "new")


def request_reprint(cs, staff):
    """CS asks for the slip again (lost, smudged).  A slip never printed is
    simply left to print when it is due."""
    if cs.status not in ("placed", "cancelled"):
        raise CsOrderError("Only a placed order has a kitchen slip.")
    if cs.printed_at is None:
        raise CsOrderError(f"{cs.reference}'s slip has not printed yet; it prints "
                           f"{SLIP_LEAD_HOURS} hours before the delivery time.")
    CsOrder.objects.filter(pk=cs.pk).update(needs_reprint=True, print_claimed_at=None,
                                            updated_by_name=getattr(staff, "name", "") or cs.updated_by_name)
    return CsOrder.objects.get(pk=cs.pk)
