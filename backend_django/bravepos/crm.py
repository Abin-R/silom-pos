"""Rolling Pinn CRM (crm.rollingpinn.com) integration.

BravePOS is the one place branches are managed (since 2026-12).  The CRM keeps
a copy of each branch, which BravePOS creates and keeps in step
(:mod:`bravepos.crm_branch_sync`); a POS branch records which CRM branch it is
in ``Branch.crm_branch_id`` so an order rung up on a till is attributed to the
right shop on the customer's side.

Eight calls, all authenticated with ``X-API-Key``.  Three are the branch copy:

* :func:`list_branches` — ``GET /branches/``.  What the CRM holds, for
  ``manage.py sync_crm_branches`` to compare against.
* :func:`create_branch` — ``POST /branches/``.  A new BravePOS branch; returns
  the ``branch_id`` to store.  Always a new CRM branch carrying the BravePOS
  id; names are not compared (old CRM branches are mapped once, by hand).
* :func:`update_branch` — ``PATCH /branches/<id>/``.  A rename, or the branch
  switched on or off.

The other five are the customer loyalty programme, driven from the till by
:mod:`bravepos.loyalty` — this module is only the wire, it holds no policy
about when any of them should be called:

* :func:`lookup_member` — ``GET /members/<phone>/``.  Points, tier and
  vouchers for one phone number.  A non-member is a *successful* answer with
  ``member: None``, not an error.
* :func:`register_member` — ``POST /members/``.  Signs a customer up.  Safe to
  repeat: a number that already has a membership comes back unchanged.
* :func:`record_order` — ``POST /orders/``.  Files a finished sale so it earns
  points and confirms the vouchers it consumed, under source ``retail``.
* :func:`void_order` — ``POST /orders/<id>/void/``.  Reverses one, taking the
  CRM's own order id — never our receipt number.
* :func:`viewer_link` — ``POST /viewer-link/``.  Mints a short-lived URL onto
  the CRM's own page for one member, so a cashier can show a customer their
  points and history without the till having to re-draw any of it.

Money crosses the wire as decimal *strings* in both directions.  Amounts are
sent as strings for the same reason they are parsed as :class:`~decimal.Decimal`
here: a float baht total is a rounding bug waiting for a big enough bill.

Config is two env vars.  ``CRM_API_KEY`` is required — with no key nothing is
sent to the CRM and there is no loyalty, and both the branch form and the till
behave exactly as they did before any of this existed.  ``CRM_API_BASE_URL`` defaults to production and is there so a dev box
can be pointed at a local CRM.  The key is a secret and this repo is public, so
it is never written down here.

Every failure — no network, a 500 from the CRM, a body that isn't the shape we
expect — is raised as :class:`CrmError` with a sentence fit to show an admin.
Nothing in here is allowed to 500 the branch form: the CRM being down must
still leave a branch editable and savable.
"""
from __future__ import annotations

import os
from decimal import Decimal
from typing import Any
from urllib.parse import quote, urlencode

import httpx


DEFAULT_BASE_URL = "https://crm.rollingpinn.com/api"

# The CRM answers in well under a second when it is up.  A branch save waits on
# the create / update, so a CRM that has stopped answering costs the admin a
# few seconds and a warning, never a hung page — and the branch is saved here
# either way.
LIST_TIMEOUT = 8.0
CREATE_TIMEOUT = 10.0
UPDATE_TIMEOUT = 10.0

# The loyalty calls are made with a cashier standing at a counter, so they get
# shorter fuses than the branch form's.  A CRM that has stopped answering must
# cost the queue a few seconds, not twenty — and dropping the branch from
# ``CRM_BRANCHES`` is there to stop it costing anything at all.
#
# 4 s (was 6 / 8 until 2026-12-08, when loyalty went to every branch): the CRM
# answers in about 0.1 s, and a sale that times out is not lost — it is kept
# on the order and ``manage.py retry_crm_sales`` sends it again (the receipt id
# makes a repeat safe).
MEMBER_TIMEOUT = 4.0
ORDER_TIMEOUT = 4.0
# Minting a viewer link happens with a customer waiting to be shown something,
# so it is held to the same short fuse as the lookup.
VIEWER_LINK_TIMEOUT = 4.0

# What the CRM files a till's sales under.  These are sales rung up by a
# cashier at a counter, so they are "retail" — not "api", which is the CRM's
# default for anything arriving over this interface and lumps our shop floor in
# with every other machine caller.
#
# It is not only a label.  The CRM scopes its replay check to receipt + source
# + member, so this value is part of the idempotency key: a receipt already
# filed under one source will not match a retry under another, and would file a
# second order.  That only reaches orders filed before this changed — a handful
# on the test branch — but it is the reason this is a single constant rather
# than something a caller passes in and can vary.
POS_SOURCE = "retail"
# Customer-service orders (the CS branch's take-order page) are online trade,
# not counter trade — decided 2026-12-02.  Chosen by the order's own source in
# bravepos.loyalty.record_sale, never by a caller.
ONLINE_SOURCE = "online"


class CrmError(RuntimeError):
    """A CRM call did not produce a usable answer.

    The message is written for the admin standing in front of the branch form,
    not for a log line — it is rendered straight into the page.
    """


class MemberNotFound(CrmError):
    """The phone number on this request has no membership in the CRM.

    Its own class because it is the one CRM failure that is *ordinary*: most
    people who buy a coffee are not in the loyalty programme, and the caller's
    reaction to that ("sign them up, then try again") is nothing like its
    reaction to a 500.  ``member_not_found`` is the only machine-readable error
    code the CRM promises; everything else arrives as a sentence.
    """


def _base_url() -> str:
    return (os.environ.get("CRM_API_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")


def _api_key() -> str:
    return (os.environ.get("CRM_API_KEY") or "").strip()


def _allowlist() -> list[str]:
    """``CRM_BRANCHES`` split into entries, each a branch name or a branch id."""
    return [part.strip() for part in (os.environ.get("CRM_BRANCHES") or "").split(",")
            if part.strip()]


def branch_allowed(branch) -> bool:
    """May this branch use the CRM at all?

    The rollout control, and deliberately an env var rather than a checkbox:
    during the testing period exactly one branch is meant to touch the CRM, and
    a setting nobody can widen from inside the backoffice is what makes that
    true.  Ticking a box on the wrong branch cannot reach a live shop; adding
    one takes a deploy.

    Fail-closed — unset means *no* branch, so a deployment that sets a key but
    forgets this stays dark rather than opening on every shop.  ``*`` lifts the
    restriction, which is the one-word edit that ends the testing period.

    Entries match a branch's name (case-insensitively, since that is how an
    admin thinks of it) or its id (which a rename cannot break).
    """
    allow = _allowlist()
    if not allow:
        return False
    if "*" in allow:
        return True
    name = (getattr(branch, "name", "") or "").strip().lower()
    branch_id = str(getattr(branch, "id", "") or "")
    # A branch still being added has no name yet, so it matches nothing and
    # gets no panel — during the testing period a link is made by editing the
    # test branch, not by creating a new one.
    return any(entry.lower() == name or entry == branch_id
               for entry in allow if name or branch_id)


def is_configured() -> bool:
    """True when a key is set, i.e. when CRM syncing should be offered at all.

    The branch form asks this first: an unconfigured deployment (a dev box, a
    fresh install) renders no CRM panel rather than a broken one.
    """
    return bool(_api_key())


def _headers() -> dict[str, str]:
    return {
        "X-API-Key": _api_key(),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _payload(resp: httpx.Response) -> dict[str, Any]:
    """The JSON body of a CRM reply, or a :class:`CrmError` explaining why not.

    A CRM that is misrouted or behind a login answers HTML with a 200 or a 404
    just as readily as it answers JSON, so the status code alone is not enough
    to trust the body.
    """
    try:
        body = resp.json()
    except ValueError:
        raise CrmError(
            f"The CRM answered {resp.status_code} but not in JSON — check that "
            f"{_base_url()} is the right address for its API."
        ) from None
    if not isinstance(body, dict):
        raise CrmError("The CRM sent back something this page can't read.")
    if resp.status_code >= 400 or body.get("ok") is False:
        detail = body.get("error") or body.get("detail") or f"HTTP {resp.status_code}"
        if detail == "member_not_found":
            raise MemberNotFound("That phone number isn't a member yet.")
        raise CrmError(f"The CRM refused the request: {detail}")
    return body


def _request(method: str, path: str, *, timeout: float,
             json_body: dict[str, Any] | None = None) -> dict[str, Any]:
    """One CRM call, with the transport failures turned into :class:`CrmError`.

    ``httpx`` raises a different exception for a DNS failure, a refused
    connection and a timeout; none of them mean anything to the caller here,
    which only ever has one reaction — give up on the CRM for this request and
    let the sale carry on without it.
    """
    url = f"{_base_url()}{path}"
    try:
        resp = httpx.request(
            method, url, headers=_headers(), json=json_body, timeout=timeout,
        )
    except httpx.HTTPError as exc:
        raise CrmError(f"Couldn't reach the CRM ({exc.__class__.__name__}).") from exc
    return _payload(resp)


def list_branches() -> list[dict[str, Any]]:
    """Every branch the CRM holds (id, name, active, bravepos_branch_id), in
    the CRM's order — the order they were created."""
    rows = _request("GET", "/branches/", timeout=LIST_TIMEOUT).get("branches")
    if not isinstance(rows, list):
        raise CrmError("The CRM's branch list came back in an unexpected shape.")
    return [row for row in rows if isinstance(row, dict) and row.get("id") is not None]


def create_branch(name: str, *, active: bool = True,
                  bravepos_branch_id: str | None = None) -> int:
    """Create the CRM copy of a BravePOS branch and return its ``id``.

    Always a new CRM branch: names are not compared, so an older CRM branch
    of the same name is left alone.  Safe to repeat: the CRM answers a
    ``bravepos_branch_id`` it already holds with that branch.
    """
    name = (name or "").strip()
    if not name:
        raise CrmError("A CRM branch needs a name.")

    body: dict[str, Any] = {"name": name, "active": bool(active)}
    if bravepos_branch_id:
        body["bravepos_branch_id"] = str(bravepos_branch_id)
    branch_id = _request(
        "POST", "/branches/", timeout=CREATE_TIMEOUT, json_body=body,
    ).get("branch_id")
    try:
        return int(branch_id)
    except (TypeError, ValueError):
        raise CrmError(
            "The CRM accepted the branch but didn't say what its id is, so "
            "there is nothing to link to."
        ) from None


def update_branch(crm_branch_id: int, *, name: str | None = None,
                  active: bool | None = None) -> dict[str, Any]:
    """Rename the CRM branch and/or switch it on or off.  Only the arguments
    given are sent.  Returns the CRM's reply (``changed``, ``branch``)."""
    body: dict[str, Any] = {}
    if name is not None:
        name = name.strip()
        if not name:
            raise CrmError("A CRM branch needs a name.")
        body["name"] = name
    if active is not None:
        body["active"] = bool(active)
    if not body:
        return {"changed": []}
    return _request("PATCH", f"/branches/{int(crm_branch_id)}/",
                    timeout=UPDATE_TIMEOUT, json_body=body)


# ─── Loyalty ────────────────────────────────────────────────────────────────
# Everything below serves the till.  The CRM identifies a customer by *phone
# number* and nothing else, and it normalises what it is given (E.164, default
# region TH) — so a number is always passed on exactly as the shop holds it.
# Half-normalising on this side is how one person ends up with two memberships.


def lookup_member(phone: str) -> dict[str, Any]:
    """Everything the CRM knows about the holder of ``phone``.

    The body is passed back as it arrived.  ``member`` is ``None`` for a number
    with no membership, which is a *successful* answer to "is this person one
    of ours" — only an unparseable or half-typed number is an error.

    ``member["available"]`` are vouchers the customer is holding and
    ``member["to_confirm"]`` ones they have already redeemed on their own
    phone.  The difference decides what a cashier may do with them; see
    :func:`bravepos.loyalty.member_for_customer`, which is where that rule
    lives.
    """
    phone = (phone or "").strip()
    if not phone:
        raise CrmError("A loyalty lookup needs a phone number.")
    # The number goes in the path, so anything with a slash or a space in it
    # would silently address a different route.
    return _request("GET", f"/members/{quote(phone, safe='')}/",
                    timeout=MEMBER_TIMEOUT)


MEMBER_SEARCH_LIMIT = 50


def search_members(query: str = "", *, limit: int = MEMBER_SEARCH_LIMIT) -> list[dict[str, Any]]:
    """Members for the till's customer picker: ``query`` is part of a name or
    of a phone number; with none, the most recent visitors come first.

    Light rows (id, phone_number, name, tier, points_balance, last_visit_at),
    no vouchers — the full member is :func:`lookup_member` once one is picked.
    A CRM without this route (before its 2026-12 member-search deploy) answers
    a 404 page, which surfaces here as a :class:`CrmError` like any other.
    """
    params = urlencode({"q": (query or "").strip(), "limit": int(limit)})
    rows = _request("GET", f"/member-search/?{params}",
                    timeout=MEMBER_TIMEOUT).get("members")
    if not isinstance(rows, list):
        raise CrmError("The CRM's member list came back in an unexpected shape.")
    return [row for row in rows if isinstance(row, dict) and row.get("phone_number")]


def register_member(phone: str, name: str, *, email: str = "",
                    birthday: str = "", gender: str = "") -> dict[str, Any]:
    """Sign a customer up, and return the CRM's reply.

    Safe to repeat and safe to race: a number that already has a membership
    comes back ``created: False`` with that member, and **nothing on it is
    touched** — not even a blank field.  This creates memberships, it never
    edits them, so a shop that corrects a name in the POS does not correct it
    in the CRM (and cannot blank one over there by accident).

    Optional details are only sent when we actually hold them.  The CRM
    validates each one and refuses the whole registration over a malformed
    birthday, so an empty string must never be sent in place of "don't know".
    """
    name = (name or "").strip()
    if not name:
        # The CRM would refuse this anyway; catching it here keeps a nameless
        # walk-in from turning into a failed round trip mid-sale.
        raise CrmError("A CRM membership needs the customer's name.")

    body: dict[str, Any] = {"phone": (phone or "").strip(), "name": name}
    if email:
        body["email"] = email
    if birthday:
        body["birthday"] = birthday
    if gender:
        body["gender"] = gender
    return _request("POST", "/members/", timeout=MEMBER_TIMEOUT, json_body=body)


def record_order(*, phone: str, amount: Decimal | str, receipt_id: str,
                 branch_id: int | None = None, staff_name: str = "",
                 reward_ids: list[int] | None = None,
                 notify: bool = True,
                 amount_before_discount: Decimal | str | None = None,
                 source: str = POS_SOURCE) -> dict[str, Any]:
    """File a finished sale against a membership.  Returns the CRM's reply.

    ``receipt_id`` is the whole of the retry safety: re-posting one the CRM has
    already recorded returns that same order rather than paying the customer
    twice, so it is required here even though the CRM would accept a blank.

    ``reward_ids`` may only usefully contain vouchers in the member's
    ``to_confirm`` list.  Anything else — one the customer is still holding,
    one belonging to somebody else, one already spent — is dropped by the CRM
    *silently*, which is why the till is not allowed to offer them (see
    :func:`bravepos.loyalty.member_for_customer`).

    ``amount_before_discount`` is the bill before the reward came off.  The
    CRM checks a voucher's minimum against it when it is sent (a ฿550 bill
    qualifies for "฿100 off, min ฿500" though ฿450 is paid); points are still
    earned on ``amount``.  A CRM older than that change ignores the field.

    Raises :class:`MemberNotFound` when the phone has no membership.  Nothing
    is written in that case, and ``auto_create_customer`` is deliberately not
    used: the name on a POS customer row is whatever a cashier typed, and a
    membership carrying "walk-in" can never be tidied up once it has orders
    against it.  Register first, then file.
    """
    receipt_id = (receipt_id or "").strip()
    if not receipt_id:
        raise CrmError("A loyalty order needs a receipt number to be safe to retry.")

    body: dict[str, Any] = {
        "phone": (phone or "").strip(),
        # A string, not a float: the CRM parses these as decimals and floors
        # the points off them, and a total that arrives as 789.9999999 earns
        # the customer one point fewer than the receipt in their hand says.
        "amount": str(Decimal(str(amount))),
        "receipt_id": receipt_id,
        "staff_name": (staff_name or "")[:200],
        "reward_ids": [int(r) for r in (reward_ids or [])],
        "notify": bool(notify),
        # Sent explicitly rather than left to the CRM's "api" default: a sale
        # rung up at a counter is retail trade, whatever pipe it reached the
        # CRM through.  See POS_SOURCE.
        "source": source,
    }
    if branch_id is not None:
        body["branch_id"] = int(branch_id)
    if amount_before_discount is not None:
        body["amount_before_discount"] = str(Decimal(str(amount_before_discount)))
    return _request("POST", "/orders/", timeout=ORDER_TIMEOUT, json_body=body)


def void_order(order_id: int, *, note: str = "") -> dict[str, Any]:
    """Reverse a filed sale: points, spend, visit count, tier and vouchers.

    Takes the CRM's own order id, which is why we store it — one receipt
    number can name several CRM orders over its life (keyed, voided, re-keyed)
    and only the caller knows which one it means.

    Idempotent: voiding an already-voided order changes nothing and answers
    ``already_voided: True``, so a retry after a timeout is safe.  There is no
    ownership check on the CRM side, so only ids we recorded ourselves are ever
    sent here.
    """
    return _request("POST", f"/orders/{int(order_id)}/void/",
                    timeout=ORDER_TIMEOUT, json_body={"note": (note or "")})


def viewer_link(phone: str, *, target: str = "member") -> dict[str, Any]:
    """A short-lived URL onto the CRM's own page for the holder of ``phone``.

    The CRM already draws a customer's points, tier, voucher wallet and order
    history far better than a cart panel ever will, so a cashier who is asked
    "how many points do I have?" is sent there rather than answered from a
    re-implementation of it here.  The reply carries ``url``, the link's ``id``
    and ``expires_in`` seconds — fifteen minutes at the time of writing.

    That URL is a **bearer credential**: its ``k`` parameter is what stands in
    for a login, so anyone holding the link can read that member until it
    lapses.  It is minted per tap, never stored, and never logged.  A link that
    did not arrive over HTTPS, or did not arrive at all, is refused here rather
    than handed to a browser — this is the one CRM reply that ends up being
    *followed* rather than rendered, and a plain-http one would put the
    credential on the wire in clear.

    ``target`` is the CRM's own switch for which page to mint; ``member`` is
    the customer-facing one and the only one the till has any use for.
    """
    phone = (phone or "").strip()
    if not phone:
        raise CrmError("A viewer link needs a phone number.")
    body = _request("POST", "/viewer-link/", timeout=VIEWER_LINK_TIMEOUT,
                    json_body={"target": target, "phone": phone})
    url = body.get("url")
    if not isinstance(url, str) or not url.lower().startswith("https://"):
        raise CrmError("The CRM didn't send back a usable link for this member.")
    return body
