"""How customer-service (CS) sales are filed to PEAK.

A retail branch files one receipt a day.  The CS branch files one receipt a
day *per channel*, because accounting books each channel to its own revenue
account (agreed with accounting 2026-12-04; see docs/instamator-migration.md, O8):

* **Normal orders** (LINE, IG, FB, Shop, TikTok): one
  receipt a day per channel.  Products, the delivery fee and any extra charge
  go to the channel's revenue account.  Payments go to the account for how
  the customer paid (Beam, transfer, cash); TikTok is always the TikTok
  receivable, since TikTok pays out later.
* **Marketing and Compensation**: one combined receipt a day, at 60% of the
  price (the delivery fee stays at its full price, as instamator did), paid
  by expense account 510127.  Each product line keeps its own revenue account.
* **HR**: one receipt a *month*, dated the month's last day, at 60%, paid by
  expense account 530112.
* **Corporate** — source Corporate, or any of the tags Corporate, Advance
  Corporate, No Receipt Corporate: not filed at all.  Accounting keeps
  corporate orders in PEAK directly (quotations, receipts), so BravePOS never
  touches them there (owner, confirmed with CS and accounting 2026-12-15).
  The sale still counts everywhere else (sales report, stock).

Where accounting said nothing, instamator's behaviour is kept (cash to
CSH001, the delivery fee at full price on the 60% receipts, Compensation's
revenue account 410120).
"""
from __future__ import annotations

import calendar
import datetime
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from .peak import BEAM_RECEIVABLE

# Source → revenue account.  The sources are bravepos.cs_orders.SOURCES.
REVENUE_ACCOUNTS = {
    "corporate": "410105",
    "instagram": "410108",
    "line": "410109",
    "marketing": "410111",
    "facebook": "410112",
    "shop": "410113",
    "tiktok_shop": "410114",
    "hr": "410118",
    "compensation": "410120",
}

# How the customer paid → where PEAK records the money.  "BSV003" and
# "CSH001" are PEAK payment-method codes; the numbers are accounts.
PAYMENT_ACCOUNTS = {
    "beam_qr": BEAM_RECEIVABLE,
    "beam_card": BEAM_RECEIVABLE,
    "transfer": "BSV003",      # Brave Brand Co. bank account (111301)
    "cash": "CSH001",
}
TIKTOK_RECEIVABLE = "113114"   # Accounts Receivable – TIKTOK

# Corporate orders are never filed to PEAK: by any corporate tag, or by the
# source alone (a Corporate order left untagged).
NOT_FILED_TAGS = {"corporate", "no_receipt_corporate", "advance_corporate"}
NOT_FILED_SOURCES = {"corporate"}

# Internal orders: filed at a share of their price, paid by an expense account.
INTERNAL_RATE = Decimal("0.6")
INTERNAL_DAILY = "internal"     # Marketing + Compensation, one receipt a day
INTERNAL_MONTHLY = "hr"         # HR, one receipt a month
INTERNAL_CHANNELS = {
    "marketing": INTERNAL_DAILY,
    "compensation": INTERNAL_DAILY,
    "hr": INTERNAL_MONTHLY,
}
EXPENSE_ACCOUNTS = {INTERNAL_DAILY: "510127", INTERNAL_MONTHLY: "530112"}

CHANNEL_LABELS = {
    INTERNAL_DAILY: "Marketing + Compensation (60%)",
    INTERNAL_MONTHLY: "HR (60%, monthly)",
}

DELIVERY_LINE = "Delivery fee"
EXTRA_LINE = "Extra charge"
# The delivery fee and extra charge are lines with no product, which
# ``peak.ensure_consolidated_product_codes`` would otherwise create a fresh
# Peak product for on every run.  These are the Peak products instamator
# already files them under (store 132's ClientPeakToken, same Peak company):
# "Shipping Price" and "Additional Charges".
FIXED_PEAK_PRODUCTS = {
    f"name:{DELIVERY_LINE}": "P01783",
    f"name:{EXTRA_LINE}": "P01045",
}
SATANG = Decimal("0.01")


def channel_label(channel):
    if channel in CHANNEL_LABELS:
        return CHANNEL_LABELS[channel]
    from .cs_orders import SOURCES
    return SOURCES.get(channel, (channel,))[0]


def month_end(day):
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def channel_for(cs):
    """The receipt a CS order's sale is filed on: a source code, ``internal``,
    ``hr``, or ``None`` when it is not filed at all."""
    if set(cs.tags or ()) & NOT_FILED_TAGS or cs.source in NOT_FILED_SOURCES:
        return None
    return INTERNAL_CHANNELS.get(cs.source, cs.source)


def is_internal(channel):
    return channel in EXPENSE_ACCOUNTS


def receipt_slot(order):
    """``(date, channel)`` of the consolidated receipt that bills ``order``,
    or ``None`` if no receipt does.  A retail bill's slot is its day with the
    channel ``""``; an HR bill's is the last day of its month."""
    if not order.branch_id or not order.created_at:
        return None
    day = timezone.localtime(order.created_at).date()
    cs = _cs_order(order)
    if cs is None:
        return day, ""
    channel = channel_for(cs)
    if channel is None:
        return None
    if channel == INTERNAL_MONTHLY:
        return month_end(day), channel
    return day, channel


def _cs_order(order):
    if getattr(order, "source", "") != "cs":
        return None
    try:
        return order.cs_order
    except Exception:       # RelatedObjectDoesNotExist: rung at the CS branch some other way
        return None


def revenue_account(cs):
    try:
        return REVENUE_ACCOUNTS[cs.source]
    except KeyError:
        raise ValueError(f"{cs.reference}: no revenue account for source {cs.source!r}")


def payment_account(cs, channel):
    if is_internal(channel):
        return EXPENSE_ACCOUNTS[channel]
    if channel == "tiktok_shop":
        return TIKTOK_RECEIVABLE
    try:
        return PAYMENT_ACCOUNTS[cs.payment_method]
    except KeyError:
        raise ValueError(f"{cs.reference}: no payment account for {cs.payment_method!r}")


def filed_amount(order, channel):
    """What the receipt records for this bill: the whole of it, or for an
    internal order 60% of it with the delivery fee at full price."""
    total = Decimal(order.total or 0)
    if not is_internal(channel):
        return total
    delivery = sum((Decimal(i.price or 0) * Decimal(i.qty or 0)
                    for i in order.items.all() if is_delivery_line(i)), Decimal("0"))
    return ((total - delivery) * INTERNAL_RATE + delivery).quantize(SATANG, rounding=ROUND_HALF_UP)


def is_delivery_line(item):
    return not item.product_id and item.name == DELIVERY_LINE


def line_for_peak(item, channel):
    """``(name, unit price)`` a CS bill line is filed as.  An extra charge is
    filed under one name whatever reason CS typed, so PEAK gets one product
    for it rather than one per wording; an internal order's lines are at 60%
    except the delivery fee."""
    name = item.name if item.product_id or item.name == DELIVERY_LINE else EXTRA_LINE
    price = Decimal(item.price or 0)
    if is_internal(channel) and not is_delivery_line(item):
        price = (price * INTERNAL_RATE).quantize(SATANG, rounding=ROUND_HALF_UP)
    return name, price


def month_window(day):
    """Aware ``[start, end)`` of ``day``'s month, in local time."""
    first = day.replace(day=1)
    nxt = month_end(day) + datetime.timedelta(days=1)
    tz = timezone.get_current_timezone()
    return (timezone.make_aware(datetime.datetime.combine(first, datetime.time.min), tz),
            timezone.make_aware(datetime.datetime.combine(nxt, datetime.time.min), tz))
