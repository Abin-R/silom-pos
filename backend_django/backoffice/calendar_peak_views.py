"""The "Click here to create PEAK receipt" link in Grab / SilomPOS calendar events.

shopify_django_app writes that link into the Google Calendar event of each Grab
(and SilomPOS) order.  It used to open a page in Shopster (instamator), which
asked for the buyer's tax-invoice details, added the Shopster login of whoever
was signed in, and posted them to shopify_django_app's
``/peak/create-receipt/<title>/``; shopify_django_app then issues the PEAK
receipt and shows its progress page.  Shopster is being shut down, so the page
lives here, behind the backoffice login: anyone who can sign in to the
backoffice may use it, every role included (see ``EVERY_ROLE_URL_NAMES``).

shopify_django_app is called server to server with ``SHOPIFY_PEAK_RECEIPT_KEY``
as ``X-API-Key``; the signed-in staff member's name and email travel with the
form so the receipt says who asked for it.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlparse

import httpx
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.shortcuts import redirect, render

logger = logging.getLogger("bravepos")

# The platforms shopify_django_app's endpoint knows.  Buzzebees is retired but
# its old calendar events may still be clicked.
PLATFORMS = ("grab", "silompos", "buzzb")
TIMEOUT_SECONDS = 30

# The buyer details, as shopify_django_app reads them (its ``shopster_response``).
FIELDS = (
    ("name", "Name", 128),
    ("tax_id", "Tax ID", 13),
    ("registered_address", "Registered address", 200),
    ("registered_country", "Country", 60),
    ("registered_province", "Province", 100),
    ("registered_city", "Sub-district", 100),
    ("registered_district", "District", 100),
    ("registered_postal_code", "Postcode", 10),
)


def _shopify_base() -> str:
    return getattr(settings, "SHOPIFY_APP_BASE_URL", "").rstrip("/")


def _params(request) -> dict:
    """The link's query string, as shopify_django_app expects it back."""
    out = {}
    for key in ("event_id", "platform", "branch_id"):
        value = (request.GET.get(key) or "").strip()
        if value:
            out[key] = value[:200]
    return out


@login_required
def calendar_peak_receipt(request, title):
    title = (title or "").strip()[:100]
    params = _params(request)
    values = {name: "" for name, _label, _max in FIELDS}
    values["registered_country"] = "Thailand"
    error = ""
    if params.get("platform") not in PLATFORMS or not title:
        error = "This link is not a PEAK receipt link from a Grab or SilomPOS calendar event."
    elif request.method == "POST":
        for name, _label, max_len in FIELDS:
            values[name] = (request.POST.get(name) or "").strip()[:max_len]
        if not values["name"]:
            error = "Name is required."
        elif values["tax_id"] and not (values["tax_id"].isdigit() and len(values["tax_id"]) == 13):
            error = "A tax ID is 13 digits."
        else:
            url, error = _send(request, title, params, values)
            if url:
                return redirect(url)
    return render(request, "backoffice/calendar_peak_receipt.html", {
        "title": title,
        "platform": params.get("platform", ""),
        "fields": [(name, label, max_len, values[name]) for name, label, max_len in FIELDS],
        "error": error,
    })


def _send(request, title, params, values):
    """Ask shopify_django_app to issue the receipt.  ``(progress_url, "")`` or
    ``("", error)``."""
    base, key = _shopify_base(), getattr(settings, "SHOPIFY_PEAK_RECEIPT_KEY", "")
    if not base or not key:
        return "", "This page is not configured yet (SHOPIFY_APP_BASE_URL / SHOPIFY_PEAK_RECEIPT_KEY)."
    staff = request.user
    payload = {
        # shopify_django_app reads params[0] as a JSON string, like Shopster sent it.
        "params": [json.dumps(params)],
        "staff_login_id": None,
        "requested_by_name": getattr(staff, "name", "") or "",
        "requested_by_email": getattr(staff, "email", "") or "",
        **values,
    }
    try:
        response = httpx.post(f"{base}/peak/create-receipt/{title}/", json=payload,
                              headers={"X-API-Key": key}, timeout=TIMEOUT_SECONDS)
        body = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("calendar PEAK receipt %s: shopify_django_app unreachable: %s", title, exc)
        return "", "Could not reach the receipt service. Try again in a minute."
    url = body.get("url") if isinstance(body, dict) else None
    if response.status_code != 200 or not url:
        detail = body.get("error") if isinstance(body, dict) else ""
        logger.warning("calendar PEAK receipt %s: refused HTTP %s %s", title, response.status_code, detail)
        return "", f"The receipt service refused this ({response.status_code}{': ' + detail if detail else ''})."
    if urlparse(url).netloc != urlparse(base).netloc:
        # Only ever send the browser on to shopify_django_app's own progress page.
        return "", "The receipt service answered with an unexpected address."
    return url, ""
