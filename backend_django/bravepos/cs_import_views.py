"""Endpoints shopify_django_app calls to import and cancel TikTok Shop orders
(rules in ``bravepos.cs_imports``).  No session: an ``X-API-Key`` header
matching ``CS_IMPORT_API_KEY`` (environment); unset answers 503.

* ``POST /api/cs/tiktok-orders`` — 201 ``{"reference", "status", "created": true}``
  for a new order, 200 with ``"created": false`` for one already imported,
  400 ``{"detail"}`` with what to fix.
* ``POST /api/cs/tiktok-orders/<order_id>/cancel`` — 200 with the CS order's
  state, or 404 when it was never imported.
"""
from __future__ import annotations

import hmac
import os

from rest_framework.decorators import api_view
from rest_framework.response import Response

from . import cs_imports
from .cs_orders import CsOrderError

API_KEY_ENV = "CS_IMPORT_API_KEY"


def _denied(request):
    expected = os.environ.get(API_KEY_ENV, "")
    if not expected:
        return Response({"detail": "CS order import is not configured."}, status=503)
    given = request.META.get("HTTP_X_API_KEY", "")
    if not hmac.compare_digest(given.encode("utf-8"), expected.encode("utf-8")):
        return Response({"detail": "Invalid API key."}, status=401)
    return None


def _state(cs, created=None):
    body = {"reference": cs.reference, "status": cs.status,
            "sale_number": cs.order.order_number if cs.order_id else ""}
    if created is not None:
        body["created"] = created
    return body


@api_view(["POST"])
def tiktok_order_import(request):
    denied = _denied(request)
    if denied:
        return denied
    if not isinstance(request.data, dict):
        return Response({"detail": "Send the order as a JSON object."}, status=400)
    try:
        cs, created = cs_imports.import_tiktok_order(request.data)
    except (cs_imports.ImportRefused, CsOrderError) as exc:
        return Response({"detail": " ".join(getattr(exc, "errors", None) or [str(exc)])}, status=400)
    return Response(_state(cs, created), status=201 if created else 200)


@api_view(["POST"])
def tiktok_order_cancel(request, order_id):
    denied = _denied(request)
    if denied:
        return denied
    cs = cs_imports.cancel_tiktok_order(order_id)
    if cs is None:
        return Response({"detail": "No CS order for that TikTok order."}, status=404)
    return Response(_state(cs))
