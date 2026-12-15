"""Shipping distance and duration of a CS delivery, as Shopster kept them.

Shopster asked Google's Distance Matrix, when an order was taken, for the
road distance and driving time from its master location (BIO HOUSE) to the
customer's pin, and stored both on the order: ``shipping_distance`` in metres
and ``shipping_duration`` in minutes — the driving minutes plus a buffer per
vehicle (BIO HOUSE: 40 for a bike, 45 for a car).  Logistics read the
distance in the calendar event; the duration set when the driver is called.
BravePOS keeps the same two numbers on ``CsOrder`` (owner, 2026-12-14).

From the CS dispatch point (``CS_DISPATCH_LAT`` / ``CS_DISPATCH_LNG``, the
Lalamove quotes' start too) with ``GOOGLE_MAPS_BROWSER_KEY`` — the same key
Shopster used for this call.  No key (tests, a dev box): nothing is asked.
"""
from __future__ import annotations

import logging

import httpx
from django.conf import settings

from . import lalamove

logger = logging.getLogger(__name__)

URL = "https://maps.googleapis.com/maps/api/distancematrix/json"
TIMEOUT = 8
# Shopster's BIO HOUSE buffers, added to the driving minutes.
# Temperature Controlled goes by car (Shopster's manual deliveries were).
BUFFER_MINUTES = {"bike": 40, "car": 45, "temp": 45}


def measure(lat, lng, vehicle="bike"):
    """``(metres, minutes)`` from the dispatch point to the pin, or
    ``(None, None)`` when Google cannot say (no key, no route, no answer)."""
    key = getattr(settings, "GOOGLE_MAPS_BROWSER_KEY", "")
    if not key or lat is None or lng is None:
        return None, None
    try:
        origin = f"{lalamove._setting('CS_DISPATCH_LAT')},{lalamove._setting('CS_DISPATCH_LNG')}"
        response = httpx.get(URL, params={"origins": origin, "destinations": f"{lat},{lng}", "key": key},
                             timeout=TIMEOUT)
        element = response.json()["rows"][0]["elements"][0]
        if element.get("status") != "OK":
            logger.warning("Distance Matrix: no route to %s,%s (%s)", lat, lng, element.get("status"))
            return None, None
        metres = int(element["distance"]["value"])
        minutes = round(int(element["duration"]["value"]) / 60) + BUFFER_MINUTES.get(vehicle, BUFFER_MINUTES["bike"])
        return metres, minutes
    except Exception:  # noqa: BLE001 — an unmeasured order still saves
        logger.warning("Distance Matrix failed for %s,%s", lat, lng, exc_info=True)
        return None, None


def refresh(cs, pin_before=None):
    """Keep ``cs.shipping_distance`` / ``shipping_duration`` current: measured
    again when a delivery's pin or vehicle changed (or was never measured),
    cleared for a pickup.  ``pin_before``: ``(lat, lng, vehicle)`` before the
    save.  Does not save."""
    if not cs.is_delivery:
        cs.shipping_distance = cs.shipping_duration = None
        return
    if cs.lat is None or cs.lng is None:
        return
    now = (cs.lat, cs.lng, cs.vehicle)
    if pin_before == now and cs.shipping_distance is not None:
        return
    metres, minutes = measure(cs.lat, cs.lng, cs.vehicle)
    if metres is not None:
        cs.shipping_distance, cs.shipping_duration = metres, minutes
