"""Loyalty at the till — the POS half of the CRM's customer programme.

:mod:`bravepos.crm` is the wire.  This module is the policy: which branches
take part, which of a member's vouchers a cashier is allowed to touch, and —
above all — what happens when the CRM is not there.

**A loyalty call may never cost a sale.**  Every entry point here returns
rather than raises, and the two that run inside a checkout write their failure
to the log and nothing else.  Points are a nice-to-have on top of a bill; a
bill that would not save because a marketing system was down is a queue of
customers at a counter and money taken with no order recorded.  If that rule
ever has to be weakened, weaken it for the *lookup* (which happens while the
cashier is still building the basket) and never for the sale.

Three things decide whether a branch takes part, and all three have to hold:

1. ``CRM_API_KEY`` is set — otherwise there is no CRM to talk to at all.
2. ``CRM_BRANCHES`` lets the branch in (:func:`crm.branch_allowed`) — the
   server-side rollout list, which no backoffice form can widen.  Emptying it
   (or dropping a branch from it) and restarting is the kill switch.
3. ``Branch.crm_branch_id`` — which CRM shop to file the sale against.  An
   order posted without one is attributed to nowhere, and the shop cannot tell
   afterwards where its loyalty trade came from.

The customer is identified by phone number and nothing else.  A POS customer
row with no phone simply has no loyalty: it is not an error and the till shows
no reward panel for them.

**The POS only reads the CRM** (2026-12-01): it never signs a customer up.  A
phone the CRM does not know earns no points and has no rewards; the customer
joins through the CRM's own app.

Where the calls sit in a sale
-----------------------------
``member_for_customer`` runs when the cashier picks a customer — early, while
the basket is still being built, so its latency is hidden.  ``record_sale``
runs inside the checkout POST, *after* the order has been committed, so a slow
CRM adds to the cashier's wait but can never roll a sale back.  That is a
deliberate trade against filing it in a background thread: a thread killed by a
worker restart loses the points silently and nothing on either side would ever
say so.  Taking the branch out of ``CRM_BRANCHES`` is the answer if the wait
ever bites.

A linked branch always does loyalty — there used to be a separate per-branch
tick (``Branch.crm_loyalty_enabled``) and it was removed on 2026-12-01; the
column is still there, unread.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from django.utils import timezone

from . import crm

logger = logging.getLogger("bravepos")

# A CRM call that failed is kept on the order (``Order.crm_retry``) and tried
# again by ``manage.py retry_crm_sales`` every 5 minutes: up to this many
# tries, or this long after the first failure, then it is given up and
# reported to Sentry so a person can put it right.
RETRY_LIMIT = 12
RETRY_WINDOW_HOURS = 24


def _owe(order, kind: str, error: Exception, **details: Any) -> None:
    """Remember that ``order`` still owes the CRM a ``kind`` call."""
    prev = order.crm_retry if isinstance(order.crm_retry, dict) else {}
    same = prev.get("kind") == kind
    order.crm_retry = {
        "kind": kind,
        "attempts": (int(prev.get("attempts") or 0) if same else 0) + 1,
        "error": str(error)[:300],
        "first_failed_at": (prev.get("first_failed_at") if same else None)
        or timezone.now().isoformat(),
        **details,
    }
    order.save(update_fields=["crm_retry"])


def _settled(order, update_fields: list[str]) -> None:
    """Nothing is owed any more: clear ``crm_retry`` (saved by the caller)."""
    if order.crm_retry is not None:
        order.crm_retry = None
        update_fields.append("crm_retry")


def _clear_owed(order) -> None:
    """Nothing is owed any more: clear ``crm_retry`` and save it."""
    if order.crm_retry is not None:
        order.crm_retry = None
        order.save(update_fields=["crm_retry"])


def enabled_for(branch) -> bool:
    """Should this branch's till be doing loyalty at all?

    Cheap and total: no exceptions, no network, safe to call on every request.
    """
    return bool(
        branch is not None
        and getattr(branch, "crm_branch_id", None)
        and crm.is_configured()
        and crm.branch_allowed(branch)
    )


# ─── Looking a customer up ──────────────────────────────────────────────────

def _threshold(raw: Any) -> float | None:
    """A CRM money field as a number the till can compare a cart total against.

    ``None`` means the voucher carries no threshold, and is emphatically not
    zero — a bug that turned one into the other would gate every reward behind
    a minimum nobody set.  Anything unparseable is treated the same way, on the
    same reasoning: a threshold we cannot read is one we must not enforce, or a
    CRM field arriving in an unexpected shape would silently lock cashiers out
    of rewards the customer is entitled to.

    A float rather than a Decimal because this crosses to the app as JSON and
    is only ever compared against a cart total.  Amounts that are *filed* with
    the CRM still go as decimal strings — see :func:`crm.record_order`.
    """
    if raw is None:
        return None
    try:
        return float(Decimal(str(raw)))
    except (ArithmeticError, TypeError, ValueError):
        return None


def _reward(row: dict[str, Any], *, redeemable: bool) -> dict[str, Any]:
    """One voucher, flattened for the till.

    ``redeemable`` is the whole point of this shape.  The CRM returns vouchers
    in two lists and only one of them is actionable: a voucher the customer is
    still *holding* can only be redeemed by them, on their own phone, and
    sending its id with an order is ignored **silently**.  A cashier looking at
    an unexplained toggle that does nothing would file it as a bug in the till
    every time, so the two kinds arrive here already told apart and the app
    renders the held ones as information rather than as a control.
    """
    return {
        "id": row.get("id"),
        "title": (row.get("about_line_1") or "Reward").strip(),
        "detail": (row.get("about_line_2") or "").strip(),
        "redeemable": redeemable,
        # The five minutes after the customer redeems.  Reported by the CRM,
        # not enforced by it — the confirm queue stays open indefinitely, so
        # this is a badge and never a reason to hide a voucher.
        "in_redemption_window": bool(row.get("in_redemption_window")),
        "expires_at": row.get("expires_at"),
        # The bill has to reach this before the voucher can be spent on it.
        # Set in the CRM, enforced there too — so a cashier who is allowed to
        # tick one under the threshold has simply had it dropped on filing,
        # with nothing on screen to say so.  The till gates it up front for
        # exactly that reason.  Null on every voucher live today; the feature
        # is new, so this path has never carried a real value yet.
        "min_order_amount": _threshold(row.get("min_order_amount")),
        # What the reward is worth, so the till can put it on the bill:
        # "free" (a free item, named only in the title — the cashier picks the
        # product), "fixed" (baht off) or "percent" (per cent off, capped at
        # ``max_discount_amount``).  Anything the CRM adds later that we do
        # not know comes through as "other" and changes no price.
        "kind": _kind(row),
        "discount_value": _threshold(row.get("discount_value")),
        "max_discount_amount": _threshold(row.get("max_discount_amount")),
    }


def _kind(row: dict[str, Any]) -> str:
    """The CRM's voucher_type/discount_type pair, as one word for the till."""
    voucher_type = str(row.get("voucher_type") or "").strip().lower()
    discount_type = str(row.get("discount_type") or "").strip().lower()
    if voucher_type == "basic":
        return "free"
    if voucher_type == "discount" and discount_type == "fixed":
        return "fixed"
    if voucher_type == "discount" and discount_type.startswith("percent"):
        return "percent"
    return "other"


def _rewards(member: dict[str, Any]) -> list[dict[str, Any]]:
    """Every voucher on a member, the ones a cashier can act on first."""
    to_confirm = member.get("to_confirm")
    available = member.get("available")
    return (
        [_reward(r, redeemable=True) for r in to_confirm or [] if isinstance(r, dict)]
        + [_reward(r, redeemable=False) for r in available or [] if isinstance(r, dict)]
    )


def _summary(member: dict[str, Any]) -> dict[str, Any]:
    """The counter-screen facts about a member, without the voucher lists."""
    tier = member.get("tier") or {}
    return {
        "id": member.get("id"),
        "name": member.get("name") or "",
        # Decimal strings, passed through untouched — the app renders them and
        # never does arithmetic on them, so there is nothing to be gained by
        # turning them into floats on the way past.
        "points_balance": str(member.get("points_balance") or "0"),
        "total_spent": str(member.get("total_spent") or "0"),
        "order_count": member.get("order_count") or 0,
        "tier": (tier.get("title") or "") if isinstance(tier, dict) else "",
    }


def member_for_customer(branch, customer) -> dict[str, Any]:
    """The loyalty panel for one chosen customer.  Read-only.

    Returns a dict the till renders directly.  ``enabled`` False means "show
    nothing" and is the answer for every ordinary reason a customer has no
    loyalty — the branch is not in the rollout, the customer has no phone on
    file — so the app has one thing to check and no error states to design for.

    A number the CRM has never seen is **not** signed up (since 2026-12-01 —
    the till only reads the CRM).  The answer is ``member: None`` with
    ``not_member: True``, and the till says the customer is not a member.

    Raises :class:`crm.CrmError` — unlike the sale-time calls below, this one
    reports upward.  It runs before any money has moved, the caller is a view
    that can turn it into a 502, and a cashier who is told the lookup failed
    can retry it; one who is told nothing would read a member's blank reward
    list as "this customer has no rewards" and send them away.
    """
    if not enabled_for(branch):
        return {"enabled": False, "reason": "branch"}

    phone = (getattr(customer, "phone", "") or "").strip()
    if not phone:
        # Not a failure.  Phone number *is* the identity in the CRM, so a
        # customer row without one cannot be looked up or created, and the
        # cashier's fix is to edit the customer — which the panel says.
        return {"enabled": False, "reason": "no_phone"}

    body = crm.lookup_member(phone)
    member = body.get("member")

    if not isinstance(member, dict):
        return {"enabled": True, "not_member": True, "member": None, "rewards": []}

    return {
        "enabled": True,
        # Echo the CRM's normalised form rather than what the shop holds, so
        # the till shows the number the loyalty programme actually knows.
        "phone": body.get("phone_number") or phone,
        "member": _summary(member),
        "rewards": _rewards(member),
    }


def customer_for_member(branch, phone: str):
    """The customer row a CRM member is rung up under, made if need be.

    The till's customer picker lists CRM members (2026-12) instead of its own
    customer book, and a bill still points at a :class:`Customer` row
    (``Order.customer``) — receipts, reports, history, tax invoices and
    :func:`record_sale` all read through it.  So picking a member finds the
    row on that phone number, or creates it, and returns it.

    The member is looked up afresh rather than trusted from the picker: the
    phone number is the membership, and a till must not be able to mint a
    customer row for a number the CRM does not know.

    Name: a new row takes the CRM's.  An existing row is renamed to match
    the CRM, except a tax-invoice buyer (``tax_id`` set), whose name is the
    one printed on their invoices — often a company's.

    Raises :class:`crm.MemberNotFound` for a number with no membership and
    :class:`crm.CrmError` when the CRM cannot be asked.
    """
    from django.db import IntegrityError, transaction

    from .customers import to_e164
    from .models import Customer

    reply = crm.lookup_member(phone)
    member = reply.get("member") if isinstance(reply, dict) else None
    if not member:
        raise crm.MemberNotFound("That phone number isn't a member.")
    e164 = to_e164(member.get("phone_number") or reply.get("phone_number") or phone)
    if not e164:
        raise crm.CrmError("The CRM sent back a member with no usable phone number.")
    name = (member.get("name") or "").strip()[:200]
    try:
        member_id = int(member.get("id"))
    except (TypeError, ValueError):
        member_id = None

    def _find():
        return Customer.objects.select_for_update().filter(phone=e164).first()

    with transaction.atomic():
        customer = _find()
        if customer is None:
            try:
                with transaction.atomic():
                    return Customer.objects.create(
                        branch=branch, phone=e164, name=name or e164,
                        crm_member_id=member_id)
            except IntegrityError:
                # Another till created it in the same moment; use theirs.
                customer = _find()
                if customer is None:
                    raise crm.CrmError("Couldn't save this member as a customer. Try again.")
        fields = []
        if member_id and customer.crm_member_id != member_id:
            customer.crm_member_id = member_id
            fields.append("crm_member_id")
        full = f"{customer.name} {customer.last_name}".strip()
        if name and not customer.tax_id and full != name:
            customer.name, customer.last_name = name, ""
            fields += ["name", "last_name"]
        if fields:
            customer.save(update_fields=fields)
    return customer


def viewer_link_for_customer(branch, customer) -> dict[str, Any]:
    """A link to the CRM's own page for this customer, for the till to open.

    The cart panel shows a points balance and the vouchers a cashier can act
    on, and that is all it will ever show — the history, the tier ladder and
    the wallet belong to the CRM, which already draws them.  So "show me my
    points" is answered by opening the CRM's page in a browser rather than by
    growing a second copy of it inside the till.

    Same two gates as :func:`member_for_customer`, and for the same reasons: a
    branch outside the rollout never touches the CRM, and a customer with no
    phone number has no membership to link to.  Both come back as
    ``enabled`` False, which the till reads as "there is nothing to open".

    Raises :class:`crm.CrmError` upward, like the lookup — no money has moved,
    the caller can turn it into a 502, and a cashier who is told the link
    failed can simply tap again.

    The URL it returns stands in for a login to that member's page for the
    quarter of an hour it lives.  Nothing keeps it: it is minted for one tap,
    passed straight out to the browser, and never written to a row or a log.
    """
    if not enabled_for(branch):
        return {"enabled": False, "reason": "branch"}

    phone = (getattr(customer, "phone", "") or "").strip()
    if not phone:
        # Phone number is the identity in the CRM, so there is no page to open
        # — the same answer the reward panel gives, for the same reason.
        return {"enabled": False, "reason": "no_phone"}

    body = crm.viewer_link(phone)
    try:
        # Passed on so the app can say how long the link is good for.  Not
        # relied on: the till opens the page immediately, and a CRM that stops
        # sending this must not stop the button working.
        expires_in = int(body.get("expires_in"))
    except (TypeError, ValueError):
        expires_in = None
    return {"enabled": True, "url": body["url"], "expires_in": expires_in}


# ─── Filing and reversing a sale ────────────────────────────────────────────

def _phone_for(order) -> str:
    """The phone number a finished order should be filed under, if any.

    Read off the *customer row*, not the order: an order carries only a name.
    A bill rung up with no customer, or against a customer since deleted, has
    no loyalty and that is the common case.
    """
    from .models import Customer  # local: models imports nothing from here

    if not order.customer_id:
        return ""
    return (
        Customer.objects.filter(pk=order.customer_id)
        .values_list("phone", flat=True)
        .first() or ""
    ).strip()


def record_sale(order, reward_ids: list[int] | None = None, *,
                amount: Decimal | None = None,
                amount_before_discount: Decimal | None = None) -> None:
    """File a completed sale with the CRM so it earns points.  Never raises.

    Call **after** the order is committed.  On success the CRM's order id is
    stored on the row, which is the only thing that makes the sale reversible
    later; on any failure the row keeps ``crm_order_id`` null and the sale
    stands, unfiled, exactly as it would have before this feature existed.

    The amount filed is ``order.total`` — the grand total on the receipt,
    including VAT and any card processing fee.  It is what the customer paid
    and what they can read back off the slip in their hand, which is the number
    they will expect their points to have been calculated from.

    A customer-service sale passes its own ``amount`` (goods only: no points
    on the delivery fee) and ``amount_before_discount``, and is filed with
    source "online" rather than "retail".
    """
    if order.crm_order_id or not enabled_for(order.branch):
        return
    phone = _phone_for(order)
    if not phone:
        _clear_owed(order)
        return

    def _file() -> dict[str, Any]:
        return crm.record_order(
            phone=phone,
            amount=order.total if amount is None else amount,
            # Our order number is the receipt id, and the CRM's idempotency key
            # with it: a retry of the same bill returns the order it already
            # made instead of paying the customer twice.
            receipt_id=order.order_number,
            branch_id=order.branch.crm_branch_id,
            staff_name=order.staff or "",
            reward_ids=reward_ids or [],
            # The bill before any discount, for the CRM's minimum check.  A
            # CRM reward never shares a bill with a shop promotion, so this is
            # the bill before the reward.  Only sent with a reward to check.
            amount_before_discount=(
                (order.subtotal if amount_before_discount is None else amount_before_discount)
                if reward_ids else None),
            source=crm.ONLINE_SOURCE if order.source == "cs" else crm.POS_SOURCE,
        )

    try:
        reply = _file()
    except crm.MemberNotFound:
        # Not a member, and the till does not sign anyone up: nothing to earn
        # points on.  Ordinary, so not a warning.
        logger.info("CRM loyalty: order %s not filed — %s is not a member",
                    order.order_number, phone)
        _clear_owed(order)
        return
    except crm.CrmError as exc:
        # The sale is already saved and the customer has already paid.  Losing
        # the bill would be a bad day; the points are not lost either — the
        # call is kept on the order and retry_crm_sales sends it again.  With
        # a reward on the bill that matters twice over: until it is filed the
        # CRM has not used the reward up.
        logger.warning("CRM loyalty: order %s not filed — %s", order.order_number, exc)
        _owe(order, "sale", exc,
             reward_ids=list(reward_ids or []),
             amount=None if amount is None else str(amount),
             amount_before_discount=(None if amount_before_discount is None
                                     else str(amount_before_discount)))
        return

    fields = ["crm_order_id"]
    _settled(order, fields)

    try:
        order.crm_order_id = int(reply.get("order_id"))
    except (TypeError, ValueError):
        # Filed, but we were not told what it is called, so it can never be
        # voided from here.  Worth a louder line than a network blip: the two
        # sides are now out of step in a way only a person can put right.
        logger.error(
            "CRM loyalty: order %s was filed but the CRM returned no order_id; "
            "it cannot be voided from the POS.", order.order_number,
        )
        if fields[1:]:
            order.save(update_fields=fields[1:])
        return
    order.save(update_fields=fields)


def reverse_sale(order, note: str = "") -> None:
    """Void this sale's CRM order: points, spend, visits, tier and vouchers.

    Never raises, for the same reason as :func:`record_sale` — a cashier
    voiding a mis-keyed bill must get the bill voided whatever the CRM is
    doing.  The CRM's void is idempotent, so a retry is harmless; what is *not*
    recoverable is a POS that refused to void.

    ``crm_order_id`` is cleared on success so the row states plainly that it is
    no longer filed anywhere, and so an un-void can file it afresh.
    """
    if not order.crm_order_id:
        # Voided before a failed filing was retried: nothing to file now.
        _clear_owed(order)
        return
    note = note or "Voided at the till."
    try:
        crm.void_order(order.crm_order_id, note=note)
    except crm.CrmError as exc:
        logger.warning(
            "CRM loyalty: order %s (CRM #%s) was voided at the till but not in "
            "the CRM — %s", order.order_number, order.crm_order_id, exc,
        )
        _owe(order, "void", exc, note=note)
        return
    order.crm_order_id = None
    fields = ["crm_order_id"]
    _settled(order, fields)
    order.save(update_fields=fields)


def refile_sale(order) -> None:
    """File a sale again after it was un-voided.  Never raises.

    The CRM has no un-void; its own prescribed correction is to void and post
    the same receipt again, which is exactly what an un-cancel here amounts to.

    The vouchers the original order confirmed are **not** re-attached.  Voiding
    released them back into the customer's confirm queue, and nothing in the
    POS remembers which ones they were — so they wait there to be put on a
    later bill, which is the right place for them and the only honest one.

    Un-voided while the void itself was still waiting to be retried: the CRM
    never voided it, so it stands as filed and the owed void is dropped.
    """
    owed = order.crm_retry if isinstance(order.crm_retry, dict) else {}
    if order.crm_order_id and owed.get("kind") == "void":
        _clear_owed(order)
        return
    record_sale(order)


def retry_owed(order) -> str:
    """Try again the CRM call ``order`` still owes.  Never raises.

    Returns what happened: ``"done"``, ``"failed"``, ``"gave_up"``,
    ``"dropped"`` (no longer owed: voided / un-voided since) or ``"skipped"``
    (the branch is out of the rollout — kept until it is back in).
    """
    owed = order.crm_retry if isinstance(order.crm_retry, dict) else None
    if not owed or owed.get("gave_up"):
        return "skipped"
    kind = owed.get("kind")
    cancelled = order.status == "cancel"
    if (kind == "sale" and (cancelled or order.crm_order_id)) or \
            (kind == "void" and (not cancelled or not order.crm_order_id)) or \
            kind not in ("sale", "void"):
        _clear_owed(order)
        return "dropped"

    try:
        first = datetime.fromisoformat(owed.get("first_failed_at") or "")
    except ValueError:
        first = None
    too_old = first is not None and timezone.now() - first > timedelta(hours=RETRY_WINDOW_HOURS)
    if int(owed.get("attempts") or 0) >= RETRY_LIMIT or too_old:
        owed["gave_up"] = True
        order.crm_retry = owed
        order.save(update_fields=["crm_retry"])
        # Error level, so Sentry raises it: a customer's points or a reward are
        # now wrong in the CRM until someone files / voids this by hand.
        logger.error(
            "CRM loyalty: gave up on the %s of order %s after %s tries — %s",
            kind, order.order_number, owed.get("attempts"), owed.get("error"),
        )
        return "gave_up"

    if kind == "void":
        reverse_sale(order, note=owed.get("note") or "")
    else:
        if not enabled_for(order.branch):
            return "skipped"

        def _money(raw):
            return None if raw in (None, "") else Decimal(str(raw))

        record_sale(order, owed.get("reward_ids") or [],
                    amount=_money(owed.get("amount")),
                    amount_before_discount=_money(owed.get("amount_before_discount")))
    order.refresh_from_db(fields=["crm_retry", "crm_order_id"])
    return "failed" if order.crm_retry else "done"
