"""Peak (peakengineapi.azurewebsites.net) integration.

Ported from Shopster's Django app (``shopify_django_app``).  Two layers:

* :func:`make_peak_request` — low-level HTTP client. Signs every request
  with the rotating Client-Token + HMAC-SHA1 timestamp signature Peak
  expects, audit-logs the round-trip in :class:`PeakRequest`, and
  re-reads :class:`PeakClientToken` on a Peak ``resCode == '600'`` (token
  expired) response.

* Consolidation — one Peak receipt per branch-day, built and issued by
  ``consolidate_daily --issue`` (see :func:`issue_consolidated_receipt`).
  This is the only thing Brave POS files to Peak.

  Until 2026-12-02 there was also a per-bill full tax invoice: a form at
  ``/receipt/<n>/tax-invoice/`` (backoffice Transactions, and earlier the
  receipt QR) that filed one bill to Peak under the buyer's name.  It was
  removed by decision.  The nine bills it filed keep ``Order.peak_queue_id``
  and ``peak_response``, and the consolidation still leaves them out, because
  Peak already holds them.

Credentials come from three env vars (.env on prod, .env or shell on
dev): ``PEAK_CONNECT_ID``, ``PEAK_USER_TOKEN``, ``PEAK_CLIENT_TOKEN``.
``PEAK_CLIENT_TOKEN`` is only used to seed :class:`PeakClientToken` on a
fresh DB — runtime always reads the token from the DB row so out-of-band
refresh flows can rotate it without restarting the app.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from datetime import datetime, timezone as dt_timezone
from decimal import Decimal
from typing import Optional

import httpx

from django.db import transaction
from django.utils import timezone as djtz

from .models import (
    ConsolidatedReceipt,
    Order,
    PeakClientToken,
    PeakProductMap,
    PeakRequest,
)


PEAK_BASE_URL = "https://peakengineapi.azurewebsites.net/api/v1"


def _get_peak_token() -> str:
    """Return the current Peak Client-Token, resolved in this order:

    1. **Shopster's ``instamator_app_clientpeaktoken`` table** on the
       shared ``instamator3`` Postgres.  Shopster's existing refresh
       flow writes the rotating token here, so reading it directly
       means we stay current automatically — no cron / sync job on our
       side.  Column index ``[1]`` matches Shopster's own
       ``get_peak_token()`` implementation.
    2. **Our own** ``PeakClientToken`` singleton row.  Acts as a manual
       override — useful if Shopster's table is briefly stale or the
       cross-app DB read is down.
    3. **Env var** ``PEAK_TOKEN`` (Shopster's naming) or
       ``PEAK_CLIENT_TOKEN`` (ours).  Last-resort seed for fresh
       installs / dev.

    Any of these returning empty falls through to the next source.
    """
    # 1. Shopster's table on the shared DB.
    try:
        from django.db import connection
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM instamator_app_clientpeaktoken "
                "ORDER BY id DESC LIMIT 1"
            )
            row = cursor.fetchone()
        if row and len(row) > 1 and row[1]:
            return row[1]
    except Exception:
        # Table missing, permission error, etc. — fall through.  We
        # deliberately swallow this so the override paths still work
        # on environments that aren't sharing Shopster's DB.
        pass

    # 2. Our manual override row.
    row_obj = PeakClientToken.objects.filter(pk="default").first()
    if row_obj and row_obj.token:
        return row_obj.token

    # 3. Env-var seed.  Seed the override row on first successful read.
    seed = (
        os.environ.get("PEAK_TOKEN", "")
        or os.environ.get("PEAK_CLIENT_TOKEN", "")
    )
    if seed:
        PeakClientToken.objects.update_or_create(
            pk="default", defaults={"token": seed},
        )
    return seed


def _peak_headers(method: str) -> dict[str, str]:
    """Build the Peak auth headers for one request.  Signature is HMAC-
    SHA1 of the current UTC timestamp keyed by PEAK_CONNECT_ID — matches
    what Shopster's existing integration sends."""
    connect_id = os.environ.get("PEAK_CONNECT_ID", "")
    user_token = os.environ.get("PEAK_USER_TOKEN", "")
    client_token = _get_peak_token()
    timestamp = datetime.now(dt_timezone.utc).strftime("%Y%m%d%H%M%S")
    signature = hmac.new(
        connect_id.encode("utf-8"),
        timestamp.encode("utf-8"),
        hashlib.sha1,
    ).hexdigest()
    return {
        "Client-Token": client_token,
        "User-Token": user_token,
        "Time-Stamp": timestamp,
        "Time-Signature": signature,
        "Content-Type": "application/json",
    }


def make_peak_request(path: str, method: str, body: Optional[dict] = None) -> dict:
    """Send a request to Peak, audit-log it, and return the JSON body.

    On a Peak ``resCode == '600'`` (client token expired) the call is
    retried up to 3 times, re-reading the token from the DB between
    attempts.  Returns the *final* parsed JSON response either way —
    caller is responsible for interpreting Peak's error codes.
    """
    url = PEAK_BASE_URL + path
    method = method.upper()

    def _send(headers: dict[str, str]) -> dict:
        if method == "POST":
            resp = httpx.post(url, headers=headers, json=body, timeout=30)
        else:
            resp = httpx.get(url, headers=headers, params=(body or {}), timeout=30)
        # Peak always answers with JSON; defensive in case of network 5xx.
        try:
            data = resp.json()
        except ValueError:
            data = {"_http_status": resp.status_code, "_text": resp.text}
        PeakRequest.objects.create(
            url=url, method=method, headers=headers, body=body, response=data,
        )
        return data

    headers = _peak_headers(method)
    response = _send(headers)

    # Token-expired retry loop.  We only re-read the token between
    # attempts — refreshing the token itself is out-of-band (admin task).
    attempts = 0
    while response.get("resCode") == "600" and attempts < 3:
        attempts += 1
        time.sleep(1)
        response = _send(_peak_headers(method))

    return response


# ─── Consolidation contact ────────────────────────────────────────────────

# A consolidated receipt bills a whole branch-day — hundreds of walk-in bills
# with no single buyer to name — so it is booked to one standing platform
# contact, exactly as the SilomPOS job books every consolidated receipt to its
# fixed PEAK_CONTACT_ID.  This is the Brave POS equivalent: "bravepos" is to
# our consolidation what "silompos" is to theirs.
CONSOLIDATION_CONTACT_NAME = "bravepos"

# Peak's id for that contact, once it exists.  The env var wins so prod and a
# test Peak account can point at different contacts; the constant is the
# fallback to paste the id into if you'd rather pin it in code the way the
# SilomPOS job does.
CONSOLIDATION_CONTACT_ID_ENV = "PEAK_BRAVEPOS_CONTACT_ID"
CONSOLIDATION_CONTACT_ID = ""


def consolidation_contact_id() -> str:
    """The Peak contact id consolidated receipts are booked to, or ``""``
    if the contact hasn't been created yet."""
    return (
        os.environ.get(CONSOLIDATION_CONTACT_ID_ENV, "")
        or CONSOLIDATION_CONTACT_ID
    ).strip()


def create_consolidation_contact(name: str = CONSOLIDATION_CONTACT_NAME) -> str:
    """Create the standing consolidation contact in Peak, return its id.

    Run ONCE per Peak account, deliberately — Peak does not upsert on contact
    name, so a second call silently creates a second "bravepos" contact and
    the branch-days issued after it point at a different customer than the
    ones before.  Callers must therefore gate this behind an explicit flag and
    persist the returned id (``PEAK_BRAVEPOS_CONTACT_ID`` in .env), never call
    it lazily per run.
    """
    resp = make_peak_request("/contacts", "POST", {
        "PeakContacts": {"contacts": [{"name": name, "type": 5}]},
    })
    try:
        return resp["PeakContacts"]["contacts"][0]["id"]
    except (KeyError, IndexError, TypeError):
        raise RuntimeError(
            f"Peak /contacts did not return a contact id for {name!r}. "
            f"Response: {resp!r}"
        )


# Accounts Receivable – BEAM.  Beam pays the money out later, so accounting
# books every Beam payment (QR, card, and the wallets Beam collects for:
# "Beam KPlus", "Beam TrueMoney", …) to this receivable rather than the bank.
BEAM_RECEIVABLE = "113115"


def retail_payment_account(branch, method: str) -> str:
    """Where a till bill's money is filed: Beam to the Beam receivable,
    everything else to the branch's own account (BSV003 unless set)."""
    if (method or "").startswith("Beam"):
        return BEAM_RECEIVABLE
    return ((branch.peak_account_code if branch else "") or "BSV003").strip() or "BSV003"


def _payment_method(account_code: str, amount: float) -> dict:
    """A Peak payment.  Peak's own payment-method codes (letters then digits:
    "BSV003" the bank, "CSH001" cash) are sent as a ``code``; a
    chart-of-accounts number (e.g. "113105") as an ``accountCode``."""
    code = (account_code or "BSV003").strip() or "BSV003"
    if code[:1].isalpha():
        return {"code": code, "amount": amount}
    return {"accountCode": code, "amount": amount}


# ─── Consolidated receipts (one per branch-day) ───────────────────────────
#
# Bills a whole branch-day to the standing "bravepos" contact through
# POST /receipts/queue.


def flag_branch_day_for_reissue(order: Order) -> bool:
    """Mark the consolidated receipt covering ``order`` as stale.  Returns
    whether a branch-day was actually flagged.

    A consolidated receipt is a snapshot of what a branch-day sold, filed the
    morning after.  A bill voided (or un-voided) afterwards makes the day's
    total wrong, and a mis-rung bill is often only caught the next morning.

    Flagging is all that happens here.  The correction is a void plus a
    replacement document: slow, able to fail, and no business running inside
    the request a cashier or customer is waiting on.  The sweep in
    ``consolidate_daily --issue`` does that work — this is the
    ``is_reconsolidate`` flag the SilomPOS job filters on, under our name for
    it.

    A day nobody has billed yet has no row to flag and needs none: it gets
    consolidated correctly the first time, because the consolidation reads the
    orders as they stand when it runs.
    """
    from .cs_peak import receipt_slot
    slot = receipt_slot(order)
    if slot is None:
        # No date, no branch, or a CS sale that is never filed to Peak.
        return False
    day, channel = slot
    return bool(
        ConsolidatedReceipt.objects
        .filter(branch_id=order.branch_id, date=day, channel=channel)
        # No queue id means nothing was ever filed for this branch-day, so
        # there is no stale document to correct.
        .exclude(peak_queue_id="")
        # .update() skips auto_now, and updated_at is how you tell a row that
        # was touched tonight from one that has been failing to reissue.
        .update(needs_reissue=True, updated_at=djtz.now())
    )


# Peak's "Receipt not found" on a void.  There is no live document under this
# code — already voided, or never materialised — so nothing is left billing
# and the reissue may proceed.  Treating it as a failure would strand a
# branch-day forever: every retry would block on re-voiding a document that
# is already gone.
VOID_NOT_FOUND = "384"


class PeakVoidFailed(Exception):
    """The superseded receipt could not be voided, so no new one may issue.

    Issuing anyway leaves two live receipts for one branch-day — the day is
    double-counted in Peak, and since the new document overwrites the stored
    response, the old code is no longer recorded anywhere and nothing detects
    it.  Failing here instead leaves the branch-day billed by its (stale)
    original receipt, which the next run retries.
    """


def void_receipt(code: str) -> Optional[dict]:
    """Void a Peak receipt.  Returns ``None`` when Peak reports no such
    document, the response otherwise, and raises :class:`PeakVoidFailed` on
    anything else."""
    resp = make_peak_request("/receipts/void", "POST", {
        "PeakReceipts": {"code": code},
    })
    peak = resp.get("PeakReceipts") or {}
    res_code = str(peak.get("resCode") or resp.get("resCode") or "")
    if res_code == VOID_NOT_FOUND:
        return None
    if res_code and res_code != "200":
        raise PeakVoidFailed(
            f"void of {code} returned resCode {res_code}: "
            f"{peak.get('resDesc') or resp.get('resDesc')}"
        )
    return resp


def ensure_consolidated_product_codes(rows: list[dict]) -> dict[str, str]:
    """Map every distinct product on a branch-day to a Peak product code.

    ``rows`` are the item rows from the consolidation payload. Known products
    come from :class:`PeakProductMap`; whatever Peak has never seen is created
    in a single POST /products, the same round-trip the per-order path makes.

    Keys are ``str(product_id)``, or ``name:<name>`` for a row whose Product
    was deleted. Those orphan rows have nothing to cache against — the map
    keys on the Product FK — so they cost one Peak product per run. That only
    happens after a product delete, and the cost is a duplicate entry in
    Peak's catalogue, never a duplicated sale.
    """
    from .cs_peak import FIXED_PEAK_PRODUCTS
    ids = {r["product_id"] for r in rows if r["product_id"]}
    codes: dict[str, str] = {
        str(m.product_id): m.peak_code
        for m in PeakProductMap.objects.filter(product_id__in=ids)
    }
    # Lines with a standing Peak product (the CS delivery fee and extra
    # charge), so they don't add a new Peak product every night.
    codes.update({
        key: code for key, code in FIXED_PEAK_PRODUCTS.items()
        if any(not r["product_id"] and f"name:{r['name']}" == key for r in rows)
    })

    # Deduplicate first: the same product appears once per price it sold at.
    to_create: dict[str, str] = {}
    for row in rows:
        key = row["product_id"] or f"name:{row['name']}"
        if key in codes or key in to_create:
            continue
        to_create[key] = row["name"] or key

    if not to_create:
        return codes

    resp = make_peak_request("/products", "POST", {"PeakProducts": {"products": [
        # Peak caps product names at 100 chars and rejects longer ones
        # outright (resCode 400), which would leave the product uncreated and
        # the whole branch-day unissuable.  The marker round-trips our key
        # through ``description`` so the response can be correlated back.
        {"name": name[:100], "description": key}
        for key, name in to_create.items()
    ]}})

    new_maps = []
    for product in (resp.get("PeakProducts") or {}).get("products") or []:
        key = str(product.get("description") or "").strip()
        if not key:
            continue
        if not product.get("code"):
            # Rejected product. Skip it rather than crash: the caller's
            # missing-code guard then refuses just this branch-day.
            print(f"Peak product create failed for {key}: {product.get('resDesc')}")
            continue
        codes[key] = product["code"]
        if not key.startswith("name:"):
            new_maps.append(PeakProductMap(
                product_id=key, peak_code=product["code"],
            ))

    if new_maps:
        PeakProductMap.objects.bulk_create(new_maps, ignore_conflicts=True)

    return codes


def build_consolidated_receipt(
    day, branch_payload: dict, contact_id: str, codes: dict[str, str],
) -> dict:
    """Return the Peak receipt body for one branch-day.

    Shaped exactly like the SilomPOS consolidation: every product goes in at
    its gross price and one ``discountTotal`` reconciles the products total
    down to the money actually taken, so
    ``products_total - discountTotal == the amount we send``.

    Raises :class:`ValueError` when the branch-day has no items or a product
    Peak never accepted — the caller skips that branch-day and reports it.
    """
    rows = branch_payload["items"]
    if not rows:
        raise ValueError("no items")

    missing = sorted({
        (r["product_id"] or f"name:{r['name']}") for r in rows
        if (r["product_id"] or f"name:{r['name']}") not in codes
    })
    if missing:
        raise ValueError(f"unmapped products: {missing}")

    issued_date = day.strftime("%Y%m%d")
    products = [
        {
            "productCode": codes[r["product_id"] or f"name:{r['name']}"],
            "name": r["name"],
            "description": r["name"],
            "quantity": r["qty"],
            "price": r["unit_price"],
            "discount": 0,
            "vatType": 3,
            "accountCode": r.get("account_code") or "410107",
        }
        for r in rows
    ]

    amount = Decimal(str(branch_payload["grand_total"]))
    products_total = Decimal(str(branch_payload["items_gross"]))
    # Derived from the already-rounded amount so that
    # products_total - discountTotal == the amount we send, exactly as the
    # SilomPOS job does it.  On a day whose card processing fees exceed the
    # discounts given, the money taken is more than the products are worth and
    # this goes negative; it is sent as-is rather than clamped, so the receipt
    # still totals to what was actually taken.  If Peak rejects it, the caller
    # reports that branch-day and the rest of the day still bills.
    discount_total = products_total - amount

    branch_name = branch_payload["branch_name"]
    branch_id = branch_payload["branch_id"]
    channel = branch_payload.get("channel") or ""
    # A retail branch pays the whole day into its one account.  The CS
    # branch's receipts carry the split themselves (Beam, bank, cash, an
    # expense account), and the parts add up to the amount.
    split = branch_payload.get("peak_payments")
    if split:
        if sum(Decimal(str(p["amount"])) for p in split) != amount:
            raise ValueError(f"payments {split!r} do not add up to {amount}")
        methods = [_payment_method(p["account"], float(p["amount"])) for p in split]
    else:
        methods = [_payment_method(branch_payload["peak_account_code"], float(amount))]

    label = f"-{branch_payload.get('channel_label') or channel}" if channel else ""
    tags = [
        f"Brave POS consolidated receipt {issued_date}",
        f"branch_name:{branch_name}",
        f"branch_id:{branch_id}",
    ]
    if channel:
        tags.append(f"channel:{channel}")

    return {
        "contact": {"id": contact_id},
        "issuedDate": issued_date,
        "discountTotal": float(discount_total),
        "taxStatus": 1,
        "remark": f"{issued_date}-{branch_name}({branch_id}){label}",
        "tags": tags,
        "isTaxInvoice": 1,
        "products": products,
        "paidPayments": {
            "paymentDate": issued_date,
            "payments": [{**m, "paymentMethod": m} for m in methods],
        },
    }


def poll_consolidated_receipt(cr: ConsolidatedReceipt, attempts: int = 5,
                              interval: float = 2.0) -> Optional[str]:
    """Poll the queue until Peak materialises the document, then store the
    payload and return its receipt code.  ``None`` while still processing, and
    ``None`` with the branch-day flagged for reissue when Peak refused it.

    The response is only written once Peak has actually produced a receipt.
    Storing the enqueue acknowledgement instead would overwrite the code of
    the document this one replaces — leaving a branch-day whose live Peak
    receipt is recorded nowhere.

    A queue entry carrying no ``code`` is a refusal, not a document.  Peak
    answers a rejected receipt with the same HTTP 200 and ``resCode`` 200 the
    accepted ones get, and puts the reason inside the entry — on 2026-09-01 it
    was ``resCode`` 399, "Cannot insert transaction because it exceeds the
    available Peak credit", for all seven branches that traded that day.
    Storing that entry as ``response`` made a refusal read like a filed
    receipt: ``peak_code`` came back empty, ``needs_reissue`` stayed false, and
    since ``--issue`` only ever looks at yesterday, nothing came back for those
    days.  80,740 THB sat unbilled and no report said so.

    So a refusal is now recorded as what it is: ``response`` is left holding
    whatever document it already held, and the row is flagged, which is the
    one thing the sweep in ``consolidate_daily --issue`` acts on.
    """
    if not cr.peak_queue_id:
        return None

    for attempt in range(attempts):
        if attempt:
            time.sleep(interval)
        resp = make_peak_request(
            "/receipts/queue", "GET", {"queueId": cr.peak_queue_id},
        )
        receipts = (resp.get("PeakReceipts") or {}).get("receipts") or []
        if not receipts:
            continue  # still in the queue — keep waiting

        code = receipts[0].get("code") or ""
        if code:
            cr.response = resp
            cr.save(update_fields=["response", "updated_at"])
            return code

        # Refused, and Peak will not change its mind about this queue id.
        # Flagging rather than retrying here: the sweep rebuilds the day from
        # the orders as they stand and enqueues afresh, which is what a
        # refused receipt needs and what a caller mid-void must not do inline.
        if not cr.needs_reissue:
            cr.needs_reissue = True
            cr.save(update_fields=["needs_reissue", "updated_at"])
        return None

    return None


def issue_consolidated_receipt(day, branch, branch_payload: dict,
                               contact_id: str, reissue: bool = False,
                               poll_attempts: int = 5) -> tuple[ConsolidatedReceipt, str]:
    """Issue (or resume) the one Peak receipt for ``branch`` on ``day``.

    Returns ``(row, action)`` where action is one of ``issued``, ``polled``,
    ``already-issued``.  Idempotent by design — the (branch, date) row is the
    record of what has been billed, so a second run polls or no-ops instead of
    enqueuing a second receipt for the same sales.
    """
    channel = branch_payload.get("channel") or ""
    cr = ConsolidatedReceipt.objects.filter(branch=branch, date=day, channel=channel).first()

    if cr and cr.peak_code and not reissue:
        return cr, "already-issued"

    # Enqueued earlier but never confirmed: finish that attempt rather than
    # start a new one, or the branch-day ends up with two live documents.
    if cr and cr.peak_queue_id and not cr.peak_code and not reissue:
        poll_consolidated_receipt(cr, attempts=poll_attempts)
        return cr, "polled"

    # Reissuing a day whose first attempt never confirmed: check the queue once
    # more before replacing it.  Peak may have materialised that document after
    # the earlier poll gave up, and a reissue that skipped the void because the
    # code was not yet *recorded* would leave two live receipts for the day.
    if cr and cr.peak_queue_id and not cr.peak_code:
        poll_consolidated_receipt(cr, attempts=1)

    # Void first, issue second.  The other order double-bills the branch-day
    # whenever the void fails.
    if cr and cr.peak_code:
        void_receipt(cr.peak_code)

    codes = ensure_consolidated_product_codes(branch_payload["items"])
    receipt = build_consolidated_receipt(day, branch_payload, contact_id, codes)

    resp = make_peak_request("/receipts/queue", "POST", {
        "PeakReceipts": {"receipts": [receipt]},
    })
    queue_id = resp.get("queueId")
    if not queue_id:
        raise RuntimeError(f"Peak did not return a queueId: {resp!r}")

    with transaction.atomic():
        cr, _ = ConsolidatedReceipt.objects.get_or_create(branch=branch, date=day, channel=channel)
        cr.peak_queue_id = queue_id
        cr.needs_reissue = False
        # response deliberately left alone until the poll confirms — see
        # poll_consolidated_receipt.
        cr.save(update_fields=["peak_queue_id", "needs_reissue", "updated_at"])
        # set(), not add(): the link table must hold exactly the bills this
        # receipt covers, or a reissued day shows bills its live document
        # never counted.
        cr.orders.set(Order.objects.filter(id__in=branch_payload["order_ids"]))

    poll_consolidated_receipt(cr, attempts=poll_attempts)
    return cr, "issued"


def retire_consolidated_receipt(cr: ConsolidatedReceipt) -> None:
    """Void a branch-day's receipt and leave that day billed by nothing.

    The end state of a flagged day with nothing left to consolidate: every bill
    on it was cancelled, or had its own Peak tax invoice (before 2026-12-02).  Peak
    will not accept a receipt with no products, so there is no replacement to
    file — and leaving the old document live keeps billing sales that are no
    longer its to bill.

    The row is kept, emptied.  It is the record that this branch-day was billed
    once and now deliberately is not, and holding the (branch, date) slot means
    a bill that later lands on that day still consolidates through the ordinary
    path.  Raises :class:`PeakVoidFailed` if the void is refused, leaving the
    row flagged for the next sweep to retry.
    """
    # Same reasoning as the reissue path: a queue id with no recorded code may
    # still have become a live document, and voiding is the only way to be sure
    # it stops billing.
    if cr.peak_queue_id and not cr.peak_code:
        poll_consolidated_receipt(cr, attempts=1)
    if cr.peak_code:
        void_receipt(cr.peak_code)

    cr.peak_queue_id = ""
    cr.response = None
    cr.needs_reissue = False
    cr.save(update_fields=[
        "peak_queue_id", "response", "needs_reissue", "updated_at",
    ])
    cr.orders.clear()
