"""The A4 tax invoice (ใบเสร็จรับเงิน / ใบกำกับภาษี) for a CS order, as a PDF.

A customer-service customer is not at a counter to be handed the till's full
tax invoice, so BravePOS makes this one to send them (decided 2026-12-02; the
layout is the A4 mockup accounting approved, 2026-12-04).  It bills exactly
the order's sale — same number, date, lines and totals as its PEAK filing.

Accounting requires the **authorised signature**: it is drawn in the seller's
"Payment Received By" block with the signer's name and the date, as on PEAK's
own documents.  The image and name are uploaded in Shop settings
(``Settings.tax_invoice_signature`` / ``tax_invoice_signer``), not kept in code.

Drawn with Pillow at 150 dpi and saved as a one- or more-page PDF, like the
receipt images (``receipt_image``), so it needs nothing new on the server.
"""
from __future__ import annotations

import io
from decimal import Decimal

from django.utils import timezone
from PIL import Image, ImageDraw, ImageFont

from . import add_ons, images
from .receipt_image import ASSETS, SHOP_DEFAULTS, _shop_lines, wrap

DPI = 150
W, H = 1240, 1754                 # A4 at 150 dpi
MARGIN = 95
CONTENT = W - 2 * MARGIN
BLACK, GREY, LIGHT, RULE = (0, 0, 0), (85, 85, 85), (242, 242, 242), (40, 40, 40)
INK = 21                          # body text size in px (~10 pt)
# Accounting (2026-12-07): the company's own logo, and branch 00000 — these
# invoices are issued by the head office, not by a branch.
LOGO = "brave-brand-logo.png"
LOGO_BOX = (260, 128)
HEAD_OFFICE_BRANCH = "00000"


class NoInvoice(Exception):
    """The order has nothing to put on a tax invoice yet."""


def _font(size, bold=False):
    return ImageFont.truetype(str(ASSETS / ("Sarabun-Bold.ttf" if bold else "Sarabun-Regular.ttf")), size)


def _money(value):
    return f"{Decimal(value or 0):,.2f}"


# ── What goes on it ──────────────────────────────────────────────────────────
def invoice_data(cs):
    """Everything the page shows, from the order's sale."""
    from .models import Settings
    order = cs.order
    if order is None:
        raise NoInvoice("The order has no sale yet: a tax invoice is issued once it is placed.")
    buyer = cs.tax_invoice if isinstance(cs.tax_invoice, dict) else {}
    if not (buyer.get("name") and buyer.get("tax_id")):
        raise NoInvoice("Add the buyer's name and tax ID (Tax invoice buyer) first.")
    shop = Settings.objects.first()
    branch = order.branch
    field = lambda obj, name: (getattr(obj, name, "") or "").strip() if obj is not None else ""  # noqa: E731
    address = [line for line in (field(branch, "address_line_1"), field(branch, "address_line_2")) if line]
    when = timezone.localtime(order.created_at)
    lines, count = [], 0
    for item in add_ons.order_lines(order):
        name_th = field(item.product, "name_th") if item.product_id else ""
        description = f"{name_th} / {item.name}" if name_th and name_th != item.name else item.name
        if item.parent_id:
            description = f"   + {description}"
        elif item.product_id:
            count += int(item.qty or 0)
        lines.append({"qty": int(item.qty or 0), "description": description,
                      "unit_price": item.price, "total": Decimal(item.price or 0) * int(item.qty or 0)})
    tax_percent = Decimal(str(shop.tax_percent if shop is not None and shop.tax_percent is not None
                              else SHOP_DEFAULTS["tax_percent"]))
    grand = Decimal(order.total or 0)
    ex_vat = (grand / (1 + tax_percent / 100)).quantize(Decimal("0.01")) if tax_percent else grand
    fee = Decimal(order.processing_fee or 0) + Decimal(order.processing_fee_vat or 0)
    signature = images.decode(field(shop, "tax_invoice_signature")) if shop is not None else None
    return {
        "shop": {
            "company": field(shop, "company_name") or SHOP_DEFAULTS["company"],
            "address": address or _shop_lines(shop),
            "phone": field(branch, "phone") or field(shop, "phone") or SHOP_DEFAULTS["phone"],
            "tax_id": field(branch, "tax_id") or field(shop, "tax_id") or SHOP_DEFAULTS["tax_id"],
            "branch": HEAD_OFFICE_BRANCH,
        },
        "buyer": {key: str(buyer.get(key) or "").strip()
                  for key in ("name", "tax_id", "branch", "address", "phone", "email")},
        "invoice": {
            "number": order.order_number, "date": when.strftime("%d/%m/%Y, %H:%M:%S"),
            "pos_number": field(shop, "pos_number") or SHOP_DEFAULTS["pos_number"],
            "pos_id": field(branch, "pos_id"), "cashier": order.staff or cs.created_by_name,
        },
        "lines": lines, "count": count,
        "payments": [(order.payment_method or "-", grand)],
        "subtotal": order.subtotal, "discount": order.discount_amount, "fee": fee,
        "total": grand - fee, "grand_total": grand, "ex_vat": ex_vat, "vat": grand - ex_vat,
        "vat_percent": tax_percent,
        "signature": signature[0] if signature else None,
        "signer": field(shop, "tax_invoice_signer"),
        "signed_on": when.strftime("%d/%m/%Y"),
    }


# ── Drawing ──────────────────────────────────────────────────────────────────
class _Pages:
    def __init__(self):
        self.pages = []
        self.new()

    def new(self):
        self.image = Image.new("RGB", (W, H), "white")
        self.draw = ImageDraw.Draw(self.image)
        self.pages.append(self.image)
        self.y = MARGIN

    def text(self, x, y, text, size=INK, bold=False, fill=BLACK, anchor="la"):
        self.draw.text((x, y), text, font=_font(size, bold), fill=fill, anchor=anchor)

    def rule(self, y, width=2, x0=MARGIN, x1=W - MARGIN):
        self.draw.line([(x0, y), (x1, y)], fill=RULE, width=width)

    def dashed(self, y, x0=MARGIN, x1=W - MARGIN):
        for x in range(x0, x1, 10):
            self.draw.line([(x, y), (min(x + 5, x1), y)], fill=GREY, width=1)


def _header(p, data):
    shop = data["shop"]
    logo = Image.open(ASSETS / LOGO).convert("RGB")
    logo.thumbnail(LOGO_BOX, Image.LANCZOS)
    p.image.paste(logo, (MARGIN, p.y + 8))
    x, y = MARGIN + LOGO_BOX[0] + 30, p.y + 2
    p.text(x, y, shop["company"], 23, bold=True)
    y += 32
    for line in shop["address"]:
        p.text(x, y, line)
        y += 28
    p.text(x, y, f"โทร / Tel: {shop['phone']}")
    y += 28
    p.text(x, y, "เลขประจำตัวผู้เสียภาษี / Tax ID: ")
    p.text(x + _font(INK).getlength("เลขประจำตัวผู้เสียภาษี / Tax ID: "), y, shop["tax_id"], bold=True)
    y += 28
    p.text(x, y, "สาขา / Branch: ")
    p.text(x + _font(INK).getlength("สาขา / Branch: "), y, shop["branch"], bold=True)
    p.y = max(p.y + LOGO_BOX[1] + 8, y + 28) + 22
    p.rule(p.y)
    p.y += 22
    p.text(W // 2, p.y, "ใบเสร็จรับเงิน / ใบกำกับภาษี", 34, bold=True, anchor="ma")
    p.y += 48
    p.text(W // 2, p.y, "Receipt / Tax Invoice", 24, bold=True, anchor="ma")
    p.y += 44
    p.rule(p.y)
    p.y += 30


def _boxes(p, data):
    buyer, inv = data["buyer"], data["invoice"]
    left_w, gap = int(CONTENT * 0.58), 28
    right_x = MARGIN + left_w + gap
    label_w = 230
    body = _font(INK)
    y = p.y + 22
    x = MARGIN + 22
    p.text(x, y, "ลูกค้า / Customer", bold=True)
    y += 32
    name = buyer["name"] + (f" ({buyer['branch']})" if buyer["branch"] else "")
    for line in wrap(name, _font(INK, True), left_w - 44):
        p.text(x, y, line, bold=True)
        y += 30
    rows = [("เลขประจำตัวผู้เสียภาษี / Tax ID:", buyer["tax_id"], True),
            ("ที่อยู่ / Address:", buyer["address"], False),
            ("โทร / Tel:", buyer["phone"], False), ("อีเมล / Email:", buyer["email"], False)]
    for label, value, bold in rows:
        if not value:
            continue
        p.text(x, y, label)
        # A label longer than the column (the tax ID's) pushes its value along.
        value_x = max(label_w, int(body.getlength(label)) + 14)
        for line in wrap(value, _font(INK, bold), left_w - 44 - value_x):
            p.text(x + value_x, y, line, bold=bold)
            y += 28
    left_bottom = y + 18
    ry = p.y + 22
    meta = (("Invoice #:", inv["number"]), ("วันที่ / Date:", inv["date"]),
            ("POS #:", inv["pos_number"]), ("POS ID:", inv["pos_id"]),
            ("พนักงาน / Cashier:", inv["cashier"]))
    value_x = right_x + 20 + max(int(body.getlength(label)) for label, _ in meta) + 14
    for label, value in meta:
        p.text(right_x + 20, ry, label)
        p.text(value_x, ry, value or "", bold=True)
        ry += 30
    bottom = max(left_bottom, ry + 18)
    p.draw.rectangle([MARGIN, p.y, MARGIN + left_w, bottom], outline=RULE, width=2)
    p.draw.rectangle([right_x, p.y, W - MARGIN, bottom], outline=RULE, width=2)
    p.y = bottom + 30


COLS = (("#", MARGIN + 22, "la"), ("Qty", MARGIN + 85, "la"), ("รายละเอียด / Description", MARGIN + 165, "la"),
        ("ราคา / Unit Price", W - MARGIN - 175, "ra"), ("Total", W - MARGIN - 18, "ra"))
DESC_WIDTH = W - MARGIN - 175 - 120 - (MARGIN + 165)


def _table_head(p):
    p.rule(p.y)
    p.draw.rectangle([MARGIN, p.y + 2, W - MARGIN, p.y + 50], fill=LIGHT)
    for label, x, anchor in COLS:
        p.text(x, p.y + 12, label, bold=True, anchor=anchor)
    p.y += 52
    p.rule(p.y, width=1)
    p.y += 10


SIGNATURE_ZONE = 330          # signatures and footer, measured up from the bottom margin


def _totals_height(data):
    rows = 5 + (1 if data["fee"] else 0)
    return max(rows * 38 + 70, 52 + 30 + 30 * len(data["payments"]) + 48) + 30


def _table(p, data):
    _table_head(p)
    for index, line in enumerate(data["lines"], start=1):
        desc = wrap(line["description"], _font(INK), DESC_WIDTH)
        row_h = 30 * len(desc) + 20
        if p.y + row_h > H - MARGIN - 60:
            p.new()
            p.text(MARGIN, p.y, f"{data['invoice']['number']} (ต่อ / continued)", bold=True)
            p.y += 40
            _table_head(p)
        top = p.y + 6
        p.text(COLS[0][1], top, str(index))
        p.text(COLS[1][1], top, str(line["qty"]))
        for i, part in enumerate(desc):
            p.text(COLS[2][1], top + 30 * i, part)
        p.text(COLS[3][1], top, _money(line["unit_price"]), anchor="ra")
        p.text(COLS[4][1], top, _money(line["total"]), anchor="ra")
        p.y += row_h
        if index < len(data["lines"]):
            p.dashed(p.y - 4)
    p.rule(p.y, width=2)
    p.y += 26
    if p.y + _totals_height(data) > H - MARGIN - SIGNATURE_ZONE:
        p.new()


def _totals(p, data):
    top = p.y
    x = MARGIN
    p.text(x, top, f"จำนวน {data['count']} ชิ้น / {data['count']} items")
    y = top + 52
    p.text(x, y, "การชำระเงิน / Payment", bold=True)
    y += 30
    for label, amount in data["payments"]:
        p.text(x, y, label)
        p.text(x + 400, y, _money(amount), anchor="ra")
        y += 30
    y += 18
    p.text(x, y, "ราคาสินค้ารวมภาษีมูลค่าเพิ่มแล้ว / Prices include VAT", 18)
    rx0, rx1 = W - MARGIN - 470, W - MARGIN
    ry = top
    rows = [("รวมยอดสินค้า / Subtotal", _money(data["subtotal"])),
            ("ส่วนลด / Discount", f"-{_money(data['discount'])}" if data["discount"] else _money(0)),
            ("รวมเป็นเงิน / Total", _money(data["total"]))]
    if data["fee"]:
        rows.append(("ค่าธรรมเนียมบัตร / Card fee", _money(data["fee"])))
    rows += [("มูลค่าสินค้าก่อน Vat / Ex-VAT", _money(data["ex_vat"])),
             (f"คิดเป็นมูลค่าภาษี {data['vat_percent']:g}% / VAT {data['vat_percent']:g}%", _money(data["vat"]))]
    for label, value in rows:
        p.text(rx0, ry, label)
        p.text(rx1, ry, value, anchor="ra")
        ry += 38
    p.rule(ry, width=1, x0=rx0)
    ry += 12
    p.text(rx0, ry, "รวมมูลค่า / Grand Total", 30, bold=True)
    p.text(rx1, ry, _money(data["grand_total"]), 30, bold=True, anchor="ra")
    ry += 48
    p.rule(ry, width=4, x0=rx0)
    p.y = max(y + 40, ry + 30)


def _signatures(p, data):
    # Kept near the foot of the page, as on the paper form.
    y = max(p.y + 20, H - MARGIN - SIGNATURE_ZONE)
    half = CONTENT // 2
    for i, (label, filled) in enumerate((("ผู้รับสินค้า / Goods Received By", False),
                                         ("ผู้รับเงิน / Payment Received By", True))):
        cx = MARGIN + half * i + half // 2
        line_y = y + 120
        if filled and data["signature"]:
            sig = Image.open(io.BytesIO(data["signature"])).convert("RGBA")
            sig.thumbnail((300, 115), Image.LANCZOS)
            p.image.paste(sig, (cx - sig.width // 2, line_y - sig.height - 4), sig)
        p.draw.line([(cx - 190, line_y), (cx + 190, line_y)], fill=RULE, width=2)
        p.text(cx, line_y + 10, label, anchor="ma")
        if filled and data["signer"]:
            p.text(cx, line_y + 40, data["signer"], bold=True, anchor="ma")
            p.text(cx, line_y + 70, f"วันที่ / Date {data['signed_on']}", anchor="ma")
        else:
            p.text(cx, line_y + 40, "วันที่ / Date ____/____/______", anchor="ma")
    foot = H - MARGIN - 95
    p.rule(foot)
    p.text(W // 2, foot + 18, "THANK YOU FOR YOUR SHOPPING", bold=True, anchor="ma")
    p.text(W // 2, foot + 48, f"Tel. {data['shop']['phone']}", anchor="ma")
    p.text(W // 2, foot + 76, "Powered by Brave POS", 17, fill=GREY, anchor="ma")


def render(data):
    """The invoice as PDF bytes."""
    p = _Pages()
    _header(p, data)
    _boxes(p, data)
    _table(p, data)
    _totals(p, data)
    _signatures(p, data)
    out = io.BytesIO()
    first, *rest = p.pages
    first.save(out, format="PDF", resolution=DPI, save_all=True, append_images=rest,
               title=f"Tax invoice {data['invoice']['number']}", author=data["shop"]["company"])
    return out.getvalue()


def render_png(data, page=0):
    """One page as PNG, for checking the layout."""
    p = _Pages()
    _header(p, data)
    _boxes(p, data)
    _table(p, data)
    _totals(p, data)
    _signatures(p, data)
    out = io.BytesIO()
    p.pages[page].save(out, format="PNG")
    return out.getvalue()
