"""TikTok Shop orders, imported into CS orders (decided 2026-11-30, C7/C8).

shopify_django_app's ``tiktok_shop_orders`` job downloads the "to ship" CSV
from TikTok Seller Center every five minutes (the CSV, not the API, because
only the CSV has the buyer's phone number), and posts each new order here.
The TikTok cancel webhook, also in shopify_django_app, cancels them here.

An imported order is a CS order at the CS branch, placed at once — TikTok has
already been paid — exactly as instamator recorded them:

* source "TikTok Shop", so it is filed on the TikTok PEAK receipt (paid to the
  TikTok receivable, 113114) and earns no CRM points;
* TikTok's own prices: each line at its "SKU Unit Original Price"; the seller
  and platform discounts together as one discount, so the total is exactly
  the "Order Amount" the buyer paid; the shipping fee as the delivery fee;
* a delivery, to the buyer's address, by the driver "Inter Express", on the
  day after next at 07:00 (instamator's rule), so its kitchen slip prints at
  once; recorded as a transfer (instamator's ``'t'``), needing no slip or map
  pin;
* the buyer's TikTok username as the customer, their phone, the recipient,
  and the buyer's message as the customer note.

Products are found, in order, by: the TikTok SKU id on a ChannelListing (a
product BravePOS created on TikTok, or one imported at cutover, possibly with
add-ons); instamator's "Seller SKU" ``p_<id>``, which is the product's
Shopster ID; a Seller SKU or product name equal to a product name at the CS
branch.  instamator matched on the SKU id against variants first, which since
at least October has filed four best sellers (Biscoff Mochi, Red Velvet
Cookies, MAMA OG, Marching Ladies) as leftover test products whose variants
share those ids; the Seller SKU does not have that problem.
"""
from __future__ import annotations

import datetime
import re
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from . import cs_orders, customers
from .cs_orders import CsOrderError
from .models import AddOn, ChannelListing, CsOrder, Driver, Product

DELIVERY_DAYS_AFTER_PAYMENT = 2
DELIVERY_HOUR = 7
CARRIER = "Inter Express"
STAFF_NAME = "TikTok import"
ZERO = Decimal("0")
# Shopster's list (custom132_tiktok_shop_order): a TikTok order to any other
# postcode was its manual delivery, now "Temperature Controlled" (owner,
# 2026-12-15).  The fee stays TikTok's shipping fee.
BANGKOK_POSTCODES = frozenset((
    "10110 10260 10600 10510 10230 10900 10150 10001 10002 10003 10210 10400 10300 10303 10170 "
    "10140 10700 10240 10250 10220 10120 10160 10800 10500 10330 10100 10200 10520 10310 10530 "
    "10010 10320 12120 13180 12110 12130 12150 11150 11130 11110 11140 11120 11000 10550 10560 "
    "10540 10130 10290 10270 10280").split())


def _postcode(address):
    """The postcode in shopify_django_app's "detail, district, province,
    postcode, country" address; else the last five-digit number in it."""
    m = re.search(r",\s*(\d{5})\s*,[^,]*$", address or "")
    if m:
        return m.group(1)
    found = re.findall(r"\b\d{5}\b", address or "")
    return found[-1] if found else ""


def _vehicle(address):
    """As Shopster: a Bangkok postcode goes by bike, any other (or none) is
    Temperature Controlled."""
    return "bike" if _postcode(address) in BANGKOK_POSTCODES else "temp"


class ImportRefused(Exception):
    """The order cannot be imported.  The message names what to fix."""


def _money(value, what):
    try:
        return Decimal(str(value if value not in (None, "") else "0")).quantize(Decimal("0.01"))
    except InvalidOperation:
        raise ImportRefused(f"{what} is not an amount: {value!r}.")


def _product(branch, item):
    """``(product, add-on names)`` for one TikTok line at the CS branch, or None."""
    sku = str(item.get("sku_id") or "")
    if sku:
        listing = (ChannelListing.objects.filter(channel="tiktok", external_sku_id=sku)
                   .select_related("product").first())
        if listing and listing.product.branch_id == branch.id:
            return listing.product, list(listing.add_ons or [])
        if listing:
            copy = Product.objects.filter(branch=branch, name__iexact=listing.product.name, active=True).first()
            if copy:
                return copy, list(listing.add_ons or [])
    seller_sku = str(item.get("seller_sku") or "").strip()
    on_sale = Product.objects.filter(branch=branch, active=True)
    if seller_sku.startswith("p_") and seller_sku[2:].isdigit():
        found = on_sale.filter(barcode=seller_sku[2:]).first()
        if found:
            return found, []
    for name in (seller_sku, str(item.get("name") or "").strip()):
        if name:
            found = on_sale.filter(name__iexact=name).first()
            if found:
                return found, []
    return None


def _lines(branch, items):
    lines, missing = [], []
    for item in items:
        found = _product(branch, item)
        if found is None:
            missing.append(f"“{item.get('name') or item.get('seller_sku') or item.get('sku_id')}” "
                           f"(SKU {item.get('sku_id') or '-'}, seller SKU {item.get('seller_sku') or '-'})")
            continue
        product, add_on_names = found
        try:
            qty = int(item.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        if qty < 1:
            raise ImportRefused(f"“{product.name}” has no quantity.")
        add_ons = []
        for name in add_on_names:
            add_on = AddOn.objects.filter(branch=branch, name__iexact=name).first()
            # The variant's price is already in TikTok's line price.
            add_ons.append({"add_on_id": str(add_on.id) if add_on else None, "name": add_on.name if add_on else name,
                            "price": "0.00", "qty": 1})
        lines.append({"product_id": str(product.id), "name": product.name,
                      "price": str(_money(item.get("unit_price"), f"The price of “{product.name}”")),
                      "qty": qty, "add_ons": add_ons})
    if missing:
        raise ImportRefused("No BravePOS product for " + "; ".join(missing)
                            + ". Create it on TikTok from BravePOS, or give it the same name at the CS branch.")
    return lines


def _delivery_at(paid_at):
    day = timezone.localtime(paid_at).date() + datetime.timedelta(days=DELIVERY_DAYS_AFTER_PAYMENT)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(DELIVERY_HOUR)))


def import_tiktok_order(data):
    """Import one TikTok order.  Returns ``(cs_order, created)``; a second
    call for the same TikTok order returns the first without changing it."""
    order_id = str(data.get("order_id") or "").strip()
    if not order_id:
        raise ImportRefused("The TikTok order ID is missing.")
    existing = CsOrder.objects.filter(channel_order_id=order_id).first()
    if existing:
        return existing, False
    paid_at = parse_datetime(str(data.get("paid_at") or ""))
    if paid_at is None:
        raise ImportRefused("The paid time could not be read.")
    if timezone.is_naive(paid_at):
        paid_at = timezone.make_aware(paid_at)
    items = data.get("items") or []
    if not items:
        raise ImportRefused("The order has no items.")

    try:
        branch = cs_orders.cs_branch()
    except CsOrderError as exc:
        raise ImportRefused(str(exc))
    lines = _lines(branch, items)
    shipping = _money(data.get("shipping_fee"), "The shipping fee")
    total = _money(data.get("total"), "The order amount")
    gross = sum((Decimal(l["price"]) * l["qty"] for l in lines), ZERO) + shipping
    # TikTok's seller and platform discounts, as one: whatever brings the
    # lines and shipping down to what the buyer paid.
    discount = gross - total
    seller = sum((_money(i.get("seller_discount"), "A seller discount") for i in items), ZERO)
    platform = _money(data.get("platform_discount"), "The platform discount")

    cs = CsOrder(
        branch=branch, channel_order_id=order_id, source="tiktok_shop", payment_method="transfer",
        customer_name=str(data.get("buyer") or "").strip()[:200] or "TikTok buyer",
        phone=customers.to_e164(str(data.get("phone") or "")) or "",
        items=lines, is_delivery=True, delivery_at=_delivery_at(paid_at),
        pickup_branch=cs_orders.default_pickup_branch(),
        address=str(data.get("address") or "").strip(),
        address_info=str(data.get("address_info") or "").strip()[:300],
        recipient_name=str(data.get("recipient") or "").strip()[:200],
        recipient_phone=customers.to_e164(str(data.get("phone") or "")) or "",
        delivery_fee=shipping, vehicle=_vehicle(str(data.get("address") or "")),
        driver=Driver.objects.filter(name__iexact=CARRIER, active=True).first(),
        extra_discount=max(discount, ZERO), extra_charge=max(-discount, ZERO),
        extra_discount_reason=f"TikTok discounts (seller ฿{seller}, platform ฿{platform})" if discount > 0 else "",
        extra_charge_reason="TikTok order amount above its lines" if discount < 0 else "",
        customer_note=str(data.get("buyer_message") or "").strip(),
        internal_note=f"TikTok Shop order {order_id}",
        created_by_name=STAFF_NAME, updated_by_name=STAFF_NAME,
    )
    errors = cs_orders.placing_errors(cs)
    if errors:
        raise ImportRefused(" ".join(errors))
    cs_orders._link_customer(cs)
    cs_orders.price(cs)
    if cs.total != total:
        raise ImportRefused(f"The order adds up to ฿{cs.total}, not the ฿{total} TikTok charged.")
    for _ in range(cs_orders.REFERENCE_RETRIES):
        cs.reference = cs_orders._next_reference()
        try:
            with transaction.atomic():
                cs.save()
            break
        except IntegrityError:
            if CsOrder.objects.filter(channel_order_id=order_id).exists():   # sent twice at once
                return CsOrder.objects.get(channel_order_id=order_id), False
            continue
    else:
        raise ImportRefused("Could not number the order; it will be tried again.")
    staff = type("Importer", (), {"name": STAFF_NAME, "pk": None})()
    cs = cs_orders.place(cs, staff, paid=total)
    return cs, True


def cancel_tiktok_order(order_id):
    """TikTok says the order was cancelled or fully refunded.  Returns the CS
    order, or None when it was never imported (the caller remembers that, so
    a later import skips it)."""
    cs = CsOrder.objects.filter(channel_order_id=str(order_id)).first()
    if cs is None:
        return None
    staff = type("Importer", (), {"name": STAFF_NAME, "pk": None})()
    return cs_orders.cancel(cs, staff)
