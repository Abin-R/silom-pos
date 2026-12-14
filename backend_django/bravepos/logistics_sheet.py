"""The logistics sheet: CS orders as a new tab of "Schedule Delivery Man".

Logistics used to pull Shopster's Google Calendar into that spreadsheet with a
Sheets add-on: a date range, the calendar and a text filter (the driver), one
click, one new tab ("TESTING DO NOT DELETE" is its layout).  The calendar is
gone, so the Customer orders page makes the same tab from the same filters
(owner, 2026-12-14): three header rows (FILTERED PERIOD / SUM DURATION,
FILTERED TEXT, CALENDAR), the column row, then one row per order with the
calendar event's title, times and description, and the add-on's columns.

Written as tech@therollingpinn.com through the service account shopify
already uses for Sheets (domain-wide delegation, Drive scope):
``GOOGLE_SERVICE_ACCOUNT_FILE`` (its JSON key on this server),
``GOOGLE_SHEETS_USER`` (default tech@), ``LOGISTICS_SHEET_ID``.
"""
from __future__ import annotations

import datetime
from decimal import Decimal

from django.conf import settings
from django.utils import timezone

from . import cs_orders
from .gateways import get_shop_settings

COLUMNS = ["START", "END", "DESCRIPTION", "DURATION", "NOTES", "LOCATION", "tiktok ID", "order id",
           "ชื่อ", "เบอร์โทร", "จำนวน", "products", "ที่อยู่", "ราคา", "ค่าส่ง", "vat", "ยอดชำระ",
           "internal_url", "Customer note"]
# No tracking_url: BravePOS has no tracking page.  "Customer note" last, on its
# own, so logistics can read it without opening NOTES (owner, 2026-12-14).
CALENDAR = "BravePOS CS"
ROW_PIXELS = 21   # one line, as the add-on's rows (its NOTES were one line of <br>s)
SCOPES = ["https://www.googleapis.com/auth/drive"]
API = "https://sheets.googleapis.com/v4/spreadsheets"


class SheetError(Exception):
    pass


def _money(value):
    value = Decimal(value or 0).quantize(Decimal("0.01"))
    return int(value) if value == value.to_integral() else float(value)


def row(cs, base_url):
    """One order as the add-on wrote it (cs_orders.logistics_summary for the
    event's title and description)."""
    start = timezone.localtime(cs.delivery_at)
    summary = cs_orders.logistics_summary(cs)
    tax = Decimal(str(get_shop_settings().tax_percent or 0))
    total = Decimal(cs.total or 0)
    vat = total - (total / (1 + tax / 100)).quantize(Decimal("0.01")) if tax else Decimal("0")
    products = ", ".join(
        f"{it['qty']}x {it['name']}" + (f" ({', '.join(a['name'] for a in it.get('add_ons') or [])})"
                                        if it.get("add_ons") else "")
        for it in cs.items or [])
    # ที่อยู่ is the delivery info (Shopster's Address Info: floor, gate, who
    # to call), as the add-on wrote it; LOCATION is the address itself.
    if cs.is_delivery:
        location, address = cs.address or "", cs.address_info or ""
    else:
        location = f"Pick up from {cs.pickup_branch.name}" if cs.pickup_branch else "Pick up"
        address = ""
    return [
        start.strftime("%d/%m/%Y %H:%M:%S"),
        (start + datetime.timedelta(hours=1)).strftime("%d/%m/%Y %H:%M:%S"),
        summary["title"], 1, summary["text"], location,
        cs.channel_order_id or "null",
        # "shopster id" in the add-on's layout; the order's own reference now
        # (owner, 2026-12-14).  An imported order's Shopster number is in NOTES.
        cs.reference,
        cs.customer_name or "", cs.phone or "",
        sum(int(it.get("qty") or 0) for it in cs.items or []), products, address,
        _money(cs_orders.items_subtotal(cs.items or [])), _money(cs.delivery_fee), _money(vat), _money(total),
        f"{base_url}/backoffice/cs/take-order/{cs.id}",
        cs.customer_note or "",
    ]


def build(orders, date_from, date_to, driver_label=""):
    """``(tab title, rows)`` for ``orders`` (already filtered and sorted)."""
    base = settings.BRAVEPOS.get("PUBLIC_BASE_URL", "https://pos.rollingpinn.com")
    rows = [row(cs, base) for cs in orders if cs.delivery_at]
    period = f"FROM {date_from:%d/%m/%Y} TO {date_to:%d/%m/%Y}"
    values = [["FILTERED PERIOD:", period, "", "SUM DURATION", len(rows)],
              ["FILTERED TEXT:", driver_label],
              ["CALENDAR", CALENDAR],
              COLUMNS] + rows
    span = f"{date_from:%d-%m-%Y}" + ("" if date_to == date_from else f" to {date_to:%d-%m-%Y}")
    title = f"BravePOS {span}" + (f" {driver_label}" if driver_label else "")
    return title[:90], values


def _session():
    path = getattr(settings, "GOOGLE_SERVICE_ACCOUNT_FILE", "")
    if not path:
        raise SheetError("Google Sheets is not set up on this server (GOOGLE_SERVICE_ACCOUNT_FILE).")
    try:
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account
    except ImportError:
        raise SheetError("The google-auth and requests packages are not installed on this server.")
    try:
        creds = service_account.Credentials.from_service_account_file(path, scopes=SCOPES).with_subject(
            getattr(settings, "GOOGLE_SHEETS_USER", "") or "tech@therollingpinn.com")
    except (OSError, ValueError) as exc:
        raise SheetError(f"The Google service account file could not be read: {exc}")
    return AuthorizedSession(creds)


def export(orders, date_from, date_to, driver_label=""):
    """Add the tab and fill it.  Returns the URL that opens it."""
    sheet_id = getattr(settings, "LOGISTICS_SHEET_ID", "")
    if not sheet_id:
        raise SheetError("No logistics spreadsheet is set (LOGISTICS_SHEET_ID).")
    title, values = build(orders, date_from, date_to, driver_label)
    session = _session()
    try:
        meta = session.get(f"{API}/{sheet_id}", params={"fields": "sheets.properties.title"}, timeout=20)
        meta.raise_for_status()
        taken = {s["properties"]["title"] for s in meta.json().get("sheets", [])}
        name, n = title, 2
        while name in taken:
            name, n = f"{title} ({n})", n + 1
        added = session.post(f"{API}/{sheet_id}:batchUpdate", timeout=20, json={"requests": [
            {"addSheet": {"properties": {"title": name, "gridProperties": {"frozenRowCount": 4}}}}]})
        added.raise_for_status()
        gid = added.json()["replies"][0]["addSheet"]["properties"]["sheetId"]
        quoted = name.replace("'", "''")
        wrote = session.put(f"{API}/{sheet_id}/values/'{quoted}'!A1", params={"valueInputOption": "RAW"},
                            json={"values": values}, timeout=30)
        wrote.raise_for_status()
        # Our NOTES have real line breaks, which make Sheets grow every row to
        # the whole summary; the add-on's were one line.  Clip NOTES and keep
        # the order rows one line high, as logistics are used to (owner,
        # 2026-12-14).  The full text is still in the cell.
        rows = len(values) - 4
        if rows:
            notes = COLUMNS.index("NOTES")
            shaped = session.post(f"{API}/{sheet_id}:batchUpdate", timeout=20, json={"requests": [
                {"repeatCell": {"range": {"sheetId": gid, "startRowIndex": 4, "endRowIndex": 4 + rows,
                                          "startColumnIndex": notes, "endColumnIndex": notes + 1},
                                "cell": {"userEnteredFormat": {"wrapStrategy": "CLIP"}},
                                "fields": "userEnteredFormat.wrapStrategy"}},
                {"updateDimensionProperties": {"range": {"sheetId": gid, "dimension": "ROWS",
                                                         "startIndex": 4, "endIndex": 4 + rows},
                                               "properties": {"pixelSize": ROW_PIXELS}, "fields": "pixelSize"}}]})
            shaped.raise_for_status()
    except SheetError:
        raise
    except Exception as exc:  # noqa: BLE001 — Google's answer, shown to whoever pressed the button
        detail = getattr(getattr(exc, "response", None), "text", "") or str(exc)
        raise SheetError(f"Google Sheets refused: {detail[:300]}")
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit#gid={gid}", name, len(values) - 4
