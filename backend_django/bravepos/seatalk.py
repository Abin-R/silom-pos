"""SeaTalk group alerts — the wire only.

A trimmed port of the Rolling Pinn Shopify app's ``seatalk/client.py``: the
same Open Platform app, the same two calls (fetch an app access token, post to
a group chat), and nothing else — this project has no bot, no cards and no
single chats.  Uses ``httpx`` rather than ``requests`` because that is what the
production virtualenv already has (see ``gateways``).

Config is env vars, all read at call time:

* ``SEATALK_APP_ID`` / ``SEATALK_APP_SECRET`` — the Open Platform app.
* ``SEATALK_DISCOUNT_GROUP_ID`` — the group "Other" discount alerts go to.
* ``SEATALK_BEAM_GROUP_ID`` — the group for a paid till Beam QR that no bill
  carries.  Optional: unset, those alerts go to the discount group.
* ``SEATALK_CS_PAYMENT_GROUP_ID`` — the "Payment made by …" card for a CS
  order's paid Beam link, as Shopster posted it.  Optional: unset, the group
  Shopster used (``CS_PAYMENT_GROUP_ID``).
* ``SEATALK_STOCK_GROUP_ID`` — repeat stock-in/out submission alerts
  (``stock_alerts``). Optional: unset, they go to Bot Testing.
* ``SEATALK_MENTION_CODES`` — ``email=employee_code`` pairs, comma-separated,
  for the people :func:`mention_tag` has to tag by code (see there).  Kept out
  of the code because this repo is public and the keys are staff emails.

The Grab stock sync's alerts (the poller going quiet) go to ``GRAB_GROUP_ID``,
set here in code — Bot Testing for now.  The inventory snapshot job's go to
``INVENTORY_GROUP_ID``, the same group.

Unset means "no alerts": :func:`send_group_text` quietly does nothing, so a dev
box or a fresh install never fails a sale over a chat message.
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Optional

import httpx
from django.core.cache import cache

log = logging.getLogger(__name__)

API_HOST = "https://openapi.seatalk.io"
TOKEN_CACHE_KEY = "bravepos_seatalk_access_token"
TIMEOUT_S = 10

# SeaTalk rejects very long messages; everything we post is short, but a
# cashier's reason is free text and could in principle be anything.
MESSAGE_LIMIT = 3000
TRIM_NOTE = "\n\n[trimmed to fit one message]"

OK = 0
ACCESS_TOKEN_EXPIRED = 100


def _app() -> tuple:
    return (os.environ.get("SEATALK_APP_ID") or "",
            os.environ.get("SEATALK_APP_SECRET") or "")


# Bot Testing.  A group ID, not a credential.
BOT_TESTING_GROUP_ID = "MzM0NzQ2MjIyOTM5"


def group_for(branch, group_id: str) -> str:
    """Where an alert about ``branch`` goes: ``group_id``, or Bot Testing when
    it is a test branch (``Branch.is_test``), so the real groups only ever
    hear about shops."""
    return BOT_TESTING_GROUP_ID if branch is not None and branch.is_test else group_id


def discount_group_id() -> str:
    return (os.environ.get("SEATALK_DISCOUNT_GROUP_ID") or "").strip()


# The group Shopster posted "Payment made by …" to for a paid CS Beam link.
# A group ID, not a credential.
CS_PAYMENT_GROUP_ID = "MjQ2MjAwMzQ5NDUw"


def cs_payment_group_id() -> str:
    return (os.environ.get("SEATALK_CS_PAYMENT_GROUP_ID") or "").strip() or CS_PAYMENT_GROUP_ID


def beam_group_id() -> str:
    return (os.environ.get("SEATALK_BEAM_GROUP_ID") or "").strip() or discount_group_id()


# Where the Grab stock sync alerts go: Bot Testing (the group stock_alerts also
# falls back to).  A group ID, not a credential.  Change it here.
GRAB_GROUP_ID = "MzM0NzQ2MjIyOTM5"


def grab_group_id() -> str:
    return GRAB_GROUP_ID


# Where the inventory snapshot job says a night was missed or failed: Bot
# Testing.  Change it here.
INVENTORY_GROUP_ID = "MzM0NzQ2MjIyOTM5"


def inventory_group_id() -> str:
    return INVENTORY_GROUP_ID


def _mention_codes() -> dict:
    out = {}
    for pair in (os.environ.get("SEATALK_MENTION_CODES") or "").split(","):
        email, _, code = pair.partition("=")
        if email.strip() and code.strip():
            out[email.strip().lower()] = code.strip()
    return out


def mention_tag(email: str) -> str:
    """An @-tag for the person with ``email``, to put inside a text message;
    "" when there is no email.  SeaTalk shows it as the person's own name.

    SeaTalk silently drops an email tag for an account that has no email set
    (the message still goes out, nobody is tagged).  Those people are tagged
    by employee code instead, from ``SEATALK_MENTION_CODES`` — the same
    overrides as ``SEATALK_CODES`` in the Shopify app's
    ``home/branch_managers.py``.
    """
    email = (email or "").strip().lower()
    if not email:
        return ""
    code = _mention_codes().get(email)
    if code:
        return f'<mention-tag target="seatalk://user?id={code}"/>'
    return f'<mention-tag target="seatalk://user?email={email}"/>'


def is_configured() -> bool:
    app_id, secret = _app()
    return bool(app_id and secret)


def fit_message(text: str, limit: int = MESSAGE_LIMIT) -> str:
    """Force ``text`` into one SeaTalk message, trimming from the end."""
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: limit - len(TRIM_NOTE)].rstrip() + TRIM_NOTE


def _refresh_token() -> str:
    app_id, secret = _app()
    res = httpx.post(f"{API_HOST}/auth/app_access_token",
                     json={"app_id": app_id, "app_secret": secret},
                     timeout=TIMEOUT_S)
    res.raise_for_status()
    data = res.json()
    if data.get("code") != OK:
        raise ValueError(f"SeaTalk token error: code {data.get('code')}")
    token = data.get("app_access_token") or ""
    # ``expire`` is an absolute unix time in SeaTalk's reply; a flat hour is
    # safely inside the token's two-hour life and needs no clock maths.
    cache.set(TOKEN_CACHE_KEY, token, 60 * 60)
    return token


def _post_message(group_id: str, message: dict, token: str) -> dict:
    res = httpx.post(
        f"{API_HOST}/messaging/v2/group_chat",
        json={"group_id": group_id, "message": message},
        headers={"Authorization": f"Bearer {token}"},
        timeout=TIMEOUT_S,
    )
    res.raise_for_status()
    return res.json()


def _post_group(group_id: str, text: str, token: str) -> dict:
    return _post_message(group_id, {"tag": "text", "text": {"content": text}}, token)


def card(title: str, description: str, buttons=()) -> dict:
    """An interactive card, as the Shopify app's ``seatalk`` package builds it:
    a title, the description (in 500-character pieces, SeaTalk's limit) and
    buttons that open a web page (``[(label, url)]``)."""
    elements = [{"element_type": "title", "title": {"text": title[:200]}}]
    description = fit_message(description)
    elements += [{"element_type": "description", "description": {"text": description[i:i + 500]}}
                 for i in range(0, len(description), 500)]
    elements += [{"element_type": "button",
                  "button": {"button_type": "redirect", "text": label,
                             "mobile_link": {"type": "web", "path": url},
                             "desktop_link": {"type": "web", "path": url}}}
                 for label, url in buttons if url]
    return {"tag": "interactive_message", "interactive_message": {"elements": elements}}


def send_group_message(group_id: str, message: dict) -> bool:
    """Post a prepared ``message`` (e.g. :func:`card`) to a SeaTalk group.
    Same contract as :func:`send_group_text`: never raises."""
    if not group_id or not is_configured():
        return False
    try:
        token = cache.get(TOKEN_CACHE_KEY) or _refresh_token()
        data = _post_message(group_id, message, token)
        if data.get("code") == ACCESS_TOKEN_EXPIRED:
            data = _post_message(group_id, message, _refresh_token())
        if data.get("code") != OK:
            log.error("SeaTalk group message refused: code %s", data.get("code"))
            return False
        return True
    except Exception:  # noqa: BLE001 — see send_group_text
        log.exception("SeaTalk group message failed")
        return False


def send_group_message_async(group_id: str, message: dict) -> Optional[threading.Thread]:
    if not group_id or not is_configured():
        return None
    t = threading.Thread(target=send_group_message, args=(group_id, message), daemon=True)
    t.start()
    return t


def send_group_text(group_id: str, text: str) -> bool:
    """Post ``text`` to a SeaTalk group.  Returns True when SeaTalk accepted it.

    Never raises: callers sit behind a sale that has already been paid for, and
    a chat message is not worth an error there.  Failures are logged (and so
    reach Sentry through its logging integration).
    """
    if not group_id or not is_configured():
        return False
    text = fit_message(text)
    try:
        token = cache.get(TOKEN_CACHE_KEY) or _refresh_token()
        data = _post_group(group_id, text, token)
        if data.get("code") == ACCESS_TOKEN_EXPIRED:
            data = _post_group(group_id, text, _refresh_token())
        if data.get("code") != OK:
            log.error("SeaTalk group message refused: code %s", data.get("code"))
            return False
        return True
    except Exception:  # noqa: BLE001 — see docstring
        log.exception("SeaTalk group message failed")
        return False


def send_group_text_async(group_id: str, text: str) -> Optional[threading.Thread]:
    """:func:`send_group_text` on a background thread.

    The alert is raised from inside the checkout request; up to two SeaTalk
    round trips must not sit between the cashier and the success screen.
    """
    if not group_id or not is_configured():
        return None
    t = threading.Thread(target=send_group_text, args=(group_id, text), daemon=True)
    t.start()
    return t
