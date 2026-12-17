"""The A4 tax invoice PDF for CS orders (bravepos.tax_invoice) and the
authorised-signature upload in Shop settings.

Run:
    python manage.py test bravepos.tests.test_cs_tax_invoice --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import base64
import io
import re
from decimal import Decimal

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from PIL import Image

from bravepos import cs_orders, tax_invoice
from bravepos.gateways import get_shop_settings
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import make_user, sign_in

BUYER = {"name": "บริษัท ตัวอย่าง เทรดดิ้ง จำกัด", "tax_id": "0105560000000", "branch": "สำนักงานใหญ่",
         "address": "123/45 ถนนพระรามที่ 4 กรุงเทพมหานคร 10330", "phone": "02-000-0000",
         "email": "accounts@example.co.th"}


def pages(pdf):
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


def png(width=400, height=150):
    out = io.BytesIO()
    Image.new("RGBA", (width, height), (20, 20, 120, 255)).save(out, "PNG")
    return out.getvalue()


class InvoiceTestCase(CsOrderTestCase):
    def placed(self, **over):
        return cs_orders.place(self.draft(tax_invoice=BUYER, **over), self.agent)

    def add_signature(self):
        shop = get_shop_settings()
        shop.tax_invoice_signature = "data:image/png;base64," + base64.b64encode(png()).decode()
        shop.tax_invoice_signer = "Accounting TRP"
        shop.save()


class DataTests(InvoiceTestCase):
    def test_it_bills_exactly_the_sale(self):
        self.add_signature()
        cs = self.placed()
        data = tax_invoice.invoice_data(cs)
        self.assertEqual(data["invoice"]["number"], cs.order.order_number)
        # Issued by the head office (accounting, 2026-12-07), whichever branch the sale is at.
        self.assertEqual(data["shop"]["branch"], "00000")
        self.assertNotIn("pos_id", data["invoice"])
        self.assertEqual(data["buyer"]["tax_id"], "0105560000000")
        self.assertEqual(data["grand_total"], cs.order.total)
        self.assertEqual(data["grand_total"], data["ex_vat"] + data["vat"])
        self.assertIn("Delivery fee", [l["description"] for l in data["lines"]])
        self.assertIn("   + Congrats sign", [l["description"] for l in data["lines"]])
        # The cake and two cookies: add-ons and the delivery fee are not items.
        self.assertEqual(data["count"], 3)
        self.assertEqual((data["signer"], data["signature"][:8]), ("Accounting TRP", b"\x89PNG\r\n\x1a\n"))

    def test_a_draft_has_no_invoice_yet(self):
        with self.assertRaisesMessage(tax_invoice.NoInvoice, "no sale yet"):
            tax_invoice.invoice_data(self.draft(tax_invoice=BUYER))

    def test_the_buyer_needs_a_name_and_tax_id(self):
        cs = cs_orders.place(self.draft(), self.agent)
        with self.assertRaisesMessage(tax_invoice.NoInvoice, "name and tax ID"):
            tax_invoice.invoice_data(cs)


class RenderTests(InvoiceTestCase):
    def test_it_is_a_one_page_a4_pdf(self):
        self.add_signature()
        pdf = tax_invoice.render(tax_invoice.invoice_data(self.placed()))
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertEqual(pages(pdf), 1)
        page = Image.open(io.BytesIO(tax_invoice.render_png(tax_invoice.invoice_data(self.placed()))))
        self.assertEqual(page.size, (1240, 1754))          # A4 at 150 dpi

    def test_a_long_order_runs_onto_a_second_page(self):
        data = tax_invoice.invoice_data(self.placed())
        data["lines"] = data["lines"] * 6
        self.assertEqual(pages(tax_invoice.render(data)), 2)

    def test_it_carries_the_brave_brand_logo(self):
        self.assertTrue((tax_invoice.ASSETS / tax_invoice.LOGO).exists())
        self.assertEqual(tax_invoice.LOGO, "brave-brand-logo.png")

    def test_without_a_signature_it_is_issued_unsigned(self):
        pdf = tax_invoice.render(tax_invoice.invoice_data(self.placed()))
        self.assertTrue(pdf.startswith(b"%PDF"))


class EndpointTests(InvoiceTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)

    def test_the_pdf_downloads_and_is_never_kept(self):
        cs = self.placed()
        response = self.client.get(reverse("backoffice:cs_order_tax_invoice", args=[cs.id]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertEqual(response["Content-Disposition"],
                         f'attachment; filename="tax-invoice-{cs.order.order_number}.pdf"')
        self.assertIn("no-store", response["Cache-Control"])

    def test_a_corrected_buyer_shows_on_the_next_download(self):
        cs = self.placed()
        url = reverse("backoffice:cs_order_tax_invoice", args=[cs.id])
        first = self.client.get(url).content
        cs.tax_invoice = dict(cs.tax_invoice, name="Corrected Buyer Co., Ltd.")
        cs.save()
        self.assertNotEqual(self.client.get(url).content, first)

    def test_a_draft_says_why_not(self):
        response = self.client.get(reverse("backoffice:cs_order_tax_invoice", args=[self.draft(tax_invoice=BUYER).id]))
        self.assertEqual(response.status_code, 400)
        self.assertIn("no sale yet", response.content.decode())

    def test_an_order_billed_by_shopster_points_there(self):
        cs = self.draft(tax_invoice=BUYER)
        cs.status, cs.shopster_order_id = "placed", 328785
        cs.save()
        response = self.client.get(reverse("backoffice:cs_order_tax_invoice", args=[cs.id]))
        self.assertContains(response, "invoiced in Shopster", status_code=400)

    def test_a_cs_agent_can_open_it(self):
        agent = make_user(username="ploy", email="ploy@example.com", role="cs")
        client = Client()
        sign_in(client, agent)
        response = client.get(reverse("backoffice:cs_order_tax_invoice", args=[self.placed().id]))
        self.assertEqual(response.status_code, 200)


class SignatureUploadTests(InvoiceTestCase):
    def post(self, user, **data):
        client = Client()
        sign_in(client, user)
        return client.post(reverse("backoffice:tax_invoice_signature"), data)

    def test_an_admin_uploads_it_and_it_is_kept_as_png(self):
        jpeg = io.BytesIO()
        Image.new("RGB", (2000, 800), "white").save(jpeg, "JPEG")
        self.post(self.agent, signer="Accounting TRP", signature=SimpleUploadedFile("sig.jpg", jpeg.getvalue()))
        shop = get_shop_settings()
        self.assertTrue(shop.tax_invoice_signature.startswith("data:image/png;base64,"))
        self.assertEqual(shop.tax_invoice_signer, "Accounting TRP")
        stored = Image.open(io.BytesIO(base64.b64decode(shop.tax_invoice_signature.split(",", 1)[1])))
        self.assertLessEqual(max(stored.size), 900)

    def test_not_an_image_is_refused(self):
        response = self.post(self.agent, signature=SimpleUploadedFile("sig.txt", b"hello"))
        self.assertEqual(get_shop_settings().tax_invoice_signature, "")
        self.assertEqual(response.status_code, 302)

    def test_it_can_be_removed(self):
        self.add_signature()
        self.post(self.agent, signer="Accounting TRP", remove="1")
        self.assertEqual(get_shop_settings().tax_invoice_signature, "")

    def test_only_an_admin_may_change_it(self):
        manager = make_user(username="mgr", email="mgr@example.com", role="cashier")
        self.post(manager, signature=SimpleUploadedFile("sig.png", png()))
        self.assertEqual(get_shop_settings().tax_invoice_signature, "")
