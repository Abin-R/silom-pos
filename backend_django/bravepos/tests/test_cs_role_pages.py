"""Which Customer orders pages each role may use (owner, 2026-12-15):
logistics has the orders list and everything done from it but not the
take-order page; packers may read the orders list and summaries; CS has all.

Run:
    python manage.py test bravepos.tests.test_cs_role_pages --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from django.test import Client
from django.urls import reverse

from bravepos.models import CsSlip
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import make_user, sign_in


class RolePagesTests(CsOrderTestCase):
    def client_for(self, role):
        client = Client()
        sign_in(client, make_user(username=f"u-{role}", email=f"{role}@example.com", role=role))
        return client

    def allowed(self, response):
        return response.status_code in (200, 302) and "/login" not in response.get("Location", "") \
            and response.status_code != 403

    def test_logistics_has_the_list_but_not_the_take_order_page(self):
        c, cs = self.client_for("logistic"), self.draft()
        page = c.get(reverse("backoffice:cs_orders"), {"to": "2099-01-01"})
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, reverse("backoffice:cs_take_order"))
        self.assertContains(page, "Export to Google Sheet")
        self.assertContains(page, "Give driver")
        self.assertEqual(c.get(reverse("backoffice:cs_order_logistics_summary", args=[cs.id])).status_code, 200)
        self.assertEqual(c.get(reverse("backoffice:cs_drivers")).status_code, 200)
        for name, args in (("cs_take_order", []), ("cs_take_order_edit", [cs.id]), ("cs_order_detail", [cs.id])):
            self.assertNotEqual(c.get(reverse(f"backoffice:{name}", args=args)).status_code, 200, name)
        self.assertNotEqual(c.post(reverse("backoffice:cs_order_cancel", args=[cs.id]), "{}",
                                   content_type="application/json").status_code, 200)

    def test_packers_read_the_list_and_summaries_only(self):
        c, cs = self.client_for("packer"), self.draft()
        page = c.get(reverse("backoffice:cs_orders"), {"to": "2099-01-01"})
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, cs.reference)
        for text in ("Give driver", "Export to Google Sheet", reverse("backoffice:cs_take_order"),
                     reverse("backoffice:cs_drivers")):
            self.assertNotContains(page, text)
        summary = c.get(reverse("backoffice:cs_order_logistics_summary", args=[cs.id]))
        self.assertEqual(summary.status_code, 200)
        self.assertNotIn("Open the order", summary.json()["text"])     # no link it cannot open
        self.assertNotEqual(c.post(reverse("backoffice:cs_orders_assign_driver"), {"order": [str(cs.id)]}).status_code, 302)
        self.assertNotEqual(c.get(reverse("backoffice:cs_take_order")).status_code, 200)
        # It refreshes itself every two minutes for packers and logistics,
        # and only for them (owner, 2026-12-16).
        self.assertEqual(page.context["auto_refresh_seconds"], 120)
        self.assertContains(page, "window.location.reload()")
        logistic_page = self.client_for("logistic").get(reverse("backoffice:cs_orders"))
        self.assertEqual(logistic_page.context["auto_refresh_seconds"], 120)
        self.assertContains(logistic_page, "window.location.reload()")
        cs_page = self.client_for("cs").get(reverse("backoffice:cs_orders"))
        self.assertEqual(cs_page.context["auto_refresh_seconds"], 0)
        self.assertNotContains(cs_page, "window.location.reload()")
        # The packer's own pages still work.
        self.assertEqual(c.get(reverse("backoffice:production_packing")).status_code, 200)

    def test_cs_keeps_everything(self):
        c, cs = self.client_for("cs"), self.draft()
        page = c.get(reverse("backoffice:cs_orders"), {"to": "2099-01-01"})
        for text in ("Give driver", "Export to Google Sheet", reverse("backoffice:cs_take_order")):
            self.assertContains(page, text)
        self.assertEqual(c.get(reverse("backoffice:cs_take_order_edit", args=[cs.id])).status_code, 200)


class ReferencePhotoLinkTests(RolePagesTests):
    """Reference photos as plain links in View summary (owner, 2026-12-15)."""

    def test_the_summary_lists_each_photo_and_packers_can_open_them(self):
        cs = self.draft()       # its transfer slip is a "payment" photo
        ref = CsSlip.objects.create(cs_order=cs, kind="reference", data=b"jpeg")
        shopster = CsSlip.objects.create(cs_order=cs, kind="reference", url="https://cdn.example.test/ref.jpg")
        payment = CsSlip.objects.get(cs_order=cs, kind="payment")
        packer = self.client_for("packer")
        text = packer.get(reverse("backoffice:cs_order_logistics_summary", args=[cs.id])).json()["text"]
        self.assertIn("Reference photos:", text)
        self.assertIn(f"/backoffice/cs/api/orders/{cs.id}/slips/{ref.id}.jpg", text)
        self.assertIn("https://cdn.example.test/ref.jpg", text)
        self.assertNotIn(str(payment.id), text)
        image = lambda client, slip: client.get(reverse("backoffice:cs_order_slip_image", args=[cs.id, slip.id]))
        self.assertEqual(image(packer, ref).status_code, 200)
        self.assertEqual(image(packer, shopster).status_code, 302)              # to Shopster's link
        self.assertEqual(image(packer, payment).status_code, 404)               # proof of payment: CS only
        self.assertEqual(image(self.client_for("logistic"), payment).status_code, 404)
        self.assertEqual(image(self.client_for("cs"), payment).status_code, 200)
