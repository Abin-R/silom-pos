"""Lalamove delivery quotes for CS orders.

CS prices a delivery as Lalamove's quote for the trip from the dispatch point
(BIO HOUSE) to the customer's pin, for the vehicle CS picks, plus a 12.5%
markup — and may then type any other fee.  Nothing is booked: Lalamove is only
asked what it would charge.

Requests are signed the way Lalamove's v3 API wants (the same as Shopster
did): ``hmac <key>:<millis>:<sha256(secret, millis\\r\\nMETHOD\\r\\npath\\r\\n\\r\\nbody)>``.

Settings: ``LALAMOVE_API_KEY`` and ``LALAMOVE_API_SECRET`` (env, secret);
``LALAMOVE_BASE_URL``; ``CS_DISPATCH_LAT`` / ``CS_DISPATCH_LNG`` /
``CS_DISPATCH_ADDRESS`` (BIO HOUSE).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time
import uuid
from decimal import Decimal, InvalidOperation

import httpx
from django.conf import settings

QUOTE_PATH = "/v3/quotations"
TIMEOUT_SECONDS = 15
MARKUP_PERCENT = Decimal("12.5")
SERVICE_TYPES = {"bike": "MOTORCYCLE", "car": "CAR"}


class LalamoveError(Exception):
    """No quote.  The message is fit to show CS."""


def _setting(name, default=""):
    return getattr(settings, name, default) or default


def signed_headers(key, secret, method, path, body_text, now_ms=None):
    timestamp = str(now_ms if now_ms is not None else round(time.time() * 1000))
    raw = f"{timestamp}\r\n{method}\r\n{path}\r\n\r\n{body_text}"
    signature = hmac.new(secret.encode("utf-8"), raw.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "Authorization": f"hmac {key}:{timestamp}:{signature}",
        "Market": "TH",
        "Request-ID": str(uuid.uuid4()),
    }


def quotation_body(lat, lng, vehicle):
    if vehicle not in SERVICE_TYPES:
        raise LalamoveError(f"Unknown vehicle {vehicle!r}.")
    return {"data": {
        "serviceType": SERVICE_TYPES[vehicle],
        "language": "th_TH",
        "stops": [
            {"coordinates": {"lat": str(_setting("CS_DISPATCH_LAT")), "lng": str(_setting("CS_DISPATCH_LNG"))},
             "address": _setting("CS_DISPATCH_ADDRESS")},
            {"coordinates": {"lat": str(lat), "lng": str(lng)}, "address": "For quote"},
        ],
    }}


def quote(lat, lng, vehicle, *, post=None):
    """Lalamove's price in baht for this trip, or :class:`LalamoveError`."""
    key, secret = _setting("LALAMOVE_API_KEY"), _setting("LALAMOVE_API_SECRET")
    if not key or not secret:
        raise LalamoveError("Lalamove quotes are not set up (LALAMOVE_API_KEY / LALAMOVE_API_SECRET).")
    body = quotation_body(lat, lng, vehicle)
    body_text = json.dumps(body)
    base = _setting("LALAMOVE_BASE_URL", "https://rest.lalamove.com").rstrip("/")
    try:
        response = (post or httpx.post)(
            base + QUOTE_PATH, content=body_text,
            headers=signed_headers(key, secret, "POST", QUOTE_PATH, body_text),
            timeout=TIMEOUT_SECONDS)
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise LalamoveError(f"Could not reach Lalamove: {exc}") from exc
    data = payload.get("data") if isinstance(payload, dict) else None
    try:
        return Decimal(str(data["priceBreakdown"]["total"]))
    except (TypeError, KeyError, InvalidOperation):
        errors = payload.get("errors") if isinstance(payload, dict) else None
        detail = "; ".join(e.get("message") or e.get("id") or "" for e in errors or [] if isinstance(e, dict))
        raise LalamoveError(f"Lalamove gave no price ({response.status_code}"
                            f"{': ' + detail if detail else ''}). Type the fee by hand.")


def delivery_fee(quoted):
    """The fee charged for a quote: the quote plus 12.5% of it rounded up to
    the baht, as Shopster worked it out."""
    quoted = Decimal(quoted)
    return quoted + Decimal(math.ceil(quoted * MARKUP_PERCENT / 100))
