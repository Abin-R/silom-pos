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

import logging
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import customers
from .gateways import BEAM_CARD_METHOD, BEAM_QR_METHOD, compute_order_charges, get_shop_settings
from .models import AddOn, Branch, CsOrder, CsSlip, Customer, Order, Product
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


def normalize_items(branch, raw_items):
    """The cart as the server prices it: only this branch's products and
    add-ons, at this branch's prices, whole quantities of at least one."""
    if not isinstance(raw_items, list):
        raise CsOrderError("Items must be a list.")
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


def price(cs):
    """Work out and store ``goods_total`` and ``total`` from the cart, the
    delivery fee, the extra charge and the discounts.  A Beam card payment adds
    the card fee the till adds, so the total is what the customer pays."""
    gross = items_subtotal(cs.items) + cs.delivery_fee + cs.extra_charge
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
    "extra_charge", "extra_charge_reason", "crm_reward", "reward_discount",
    "payment_method", "customer_note", "internal_note", "tax_invoice",
)


def _apply(cs, data):
    """Copy ``data`` onto ``cs`` (only the keys it carries), checking each."""
    errors = []
    for key in EDITABLE:
        if key not in data:
            continue
        value = data[key]
        if key in ("delivery_fee", "extra_discount", "extra_charge", "reward_discount"):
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
        cs.items = normalize_items(cs.branch, data["items"])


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
    if not cs.customer_name:
        errors.append("The customer's name is required.")
    if cs.is_delivery:
        if not cs.address:
            errors.append("A delivery needs an address.")
        if cs.lat is None or cs.lng is None:
            errors.append("A delivery needs its map pin.")
    if cs.source != "shop" and cs.delivery_at is None:
        errors.append("Choose the delivery or pickup date and time.")
    if cs.payment_method == "transfer" and not (cs.pk and cs.slips.exists()):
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
        _apply(cs, data)
        _link_customer(cs)
        price(cs)
        cs.updated_by_name = name
        if cs.reference:
            cs.save()
            return cs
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
        return_bill_stock(order, staff)
        order.status = "cancel"
        order.cancel_type = "void"
        order.stock_returned = True
        order.voided_by = getattr(staff, "name", "") or ""
        order.voided_at = timezone.now()
        order.save(update_fields=["status", "cancel_type", "stock_returned", "voided_by", "voided_at"])
    flag_branch_day_for_reissue(order)
    logger.info("CS sale %s voided: %s", order.order_number, reason)
    return order


def place(cs, staff, *, gateway_ids=None, paid=None):
    """Ring up a paid draft.  Transfer and cash are paid the moment they are
    placed; a Beam order is placed by :func:`record_beam_payment`."""
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status != "draft":
            raise CsOrderError(f"{cs.reference} is already {cs.get_status_display().lower()}.")
        if cs.payment_method in BEAM and paid is None:
            raise CsOrderError("A Beam order is placed when Beam confirms the payment.")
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
        return cs


def edit_placed(cs, data, staff):
    """Change a paid order: void its sale and ring up the corrected one.  A
    higher price leaves the difference outstanding; the kitchen gets a new slip."""
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        if cs.status != "placed":
            raise CsOrderError(f"Only a placed order is edited; {cs.reference} is "
                               f"{cs.get_status_display().lower()}.")
        _apply(cs, data)
        errors = placing_errors(cs)
        if errors:
            raise CsOrderError(errors)
        _link_customer(cs)
        old = cs.order
        if old is not None:
            _void_sale(old, staff, f"{cs.reference} edited")
            cs.sale_history = list(cs.sale_history or []) + [old.order_number]
        cs.order = _ring_sale(cs, staff)
        cs.needs_reprint = cs.printed_at is not None
        cs.updated_by_name = getattr(staff, "name", "") or cs.updated_by_name
        cs.save()
        return cs


def cancel(cs, staff):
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
        cs.save()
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
    """Beam says ``amount`` was paid on one of this order's links.  A draft
    paid in full is placed; on a placed order it settles the outstanding top-up."""
    amount = _money(amount)
    if cs.status == "draft":
        if amount < cs.total:
            raise CsOrderError(f"{cs.reference}: ฿{amount} paid of ฿{cs.total}; not placed.")
        return place(cs, staff, paid=amount,
                     gateway_ids={"beam_charge_id": charge_id, "beam_link_id": link_id})
    with transaction.atomic():
        cs = CsOrder.objects.select_for_update().get(pk=cs.pk)
        cs.paid_amount += amount
        cs.save(update_fields=["paid_amount", "updated_at"])
        return cs


def add_slip(cs, fileobj, staff):
    """Keep a transfer slip photo with the order.  Raises ``images.InvalidImage``
    for anything that is not a readable image."""
    from . import images
    data, width, height = images.compress_attachment(fileobj)
    return CsSlip.objects.create(cs_order=cs, data=data, width=width, height=height,
                                 uploaded_by_name=getattr(staff, "name", "") or "")
