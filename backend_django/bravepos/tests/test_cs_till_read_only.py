"""The CS team branch's till is read-only.

One tablet at the CS branch prints the kitchen slips.  Everything the branch
sells is rung up by the backoffice, so a till signed in there may read and
print but not change anything: every write is refused by
``bravepos_api.middleware.CsTillReadOnlyMiddleware``, whatever app build sent it.

Run:
    python manage.py test bravepos.tests.test_cs_till_read_only \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from django.test import TestCase
from rest_framework.test import APIClient

from bravepos.models import (
    Customer, ParkedOrder, Settings, Shift, StockDocument,
)
from bravepos.tests.factories import make_branch, make_order, make_product, make_shop
from bravepos.tests.test_staff_permissions import make_staff, till_login


class CsTillReadOnlyTests(TestCase):

    def setUp(self):
        make_shop()
        self.cs = make_branch("Biohouse CS team")
        self.cs.is_cs = True
        self.cs.save()
        self.shop = make_branch("BIO HOUSE")
        self.product = make_product(self.cs)
        self.order = make_order(self.cs, [self.product])

    def tablet(self, branch, role="cashier"):
        client = APIClient()
        staff = make_staff(branch, role, f"{role.title()}{branch.pk.hex[:6]}", "1234")
        body = till_login(client, branch, staff, "1234")
        return client, body

    def assertRefused(self, response):
        self.assertEqual(response.status_code, 403, response.content)
        self.assertEqual(response.json()["code"], "read_only_branch")
        self.assertIn("read-only", response.json()["detail"])

    # ── writes are refused, for admin and cashier alike ───────────────────
    def test_every_kind_of_write_is_refused(self):
        for role in ("cashier", "admin"):
            client, _ = self.tablet(self.cs, role)
            with self.subTest(role=role):
                self.assertRefused(client.post("/api/orders", {"items": []}, format="json"))
                self.assertRefused(client.post("/api/shifts/open", {"opening_cash": 0}, format="json"))
                self.assertRefused(client.post("/api/shifts/movement", {}, format="json"))
                self.assertRefused(client.put("/api/shifts/close", {}, format="json"))
                self.assertRefused(client.put("/api/settings", {"company_name": "X"}, format="json"))
                self.assertRefused(client.patch(f"/api/products/{self.product.id}",
                                                {"is_favorite": True}, format="json"))
                self.assertRefused(client.post("/api/customers", {"name": "Nok", "phone": "0811111111"},
                                               format="json"))
                self.assertRefused(client.post("/api/stock-documents", {"type": "in", "items": []},
                                               format="json"))
                self.assertRefused(client.post("/api/parked-orders", {"items": []}, format="json"))
                self.assertRefused(client.post("/api/shift-categories", {"name": "Tips"}, format="json"))
                self.assertRefused(client.put(f"/api/orders/{self.order.id}/status",
                                              {"status": "voided"}, format="json"))
        self.assertFalse(Shift.objects.filter(branch=self.cs).exists())
        self.assertFalse(Customer.objects.filter(name="Nok").exists())
        self.assertFalse(StockDocument.objects.filter(branch=self.cs).exists())
        self.assertFalse(ParkedOrder.objects.filter(branch=self.cs).exists())
        self.product.refresh_from_db()
        self.assertFalse(self.product.is_favorite)
        self.assertNotEqual(Settings.objects.get(id="shop").company_name, "X")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "completed")

    def test_the_trailing_slash_spelling_is_refused_too(self):
        client, _ = self.tablet(self.cs)
        self.assertRefused(client.post("/api/customers/", {"name": "Nok"}, format="json"))
        self.assertRefused(client.post("/api/orders/", {"items": []}, format="json"))

    # ── reading, printing and signing out still work ───────────────────────
    def test_reads_and_slip_printing_still_work(self):
        client, _ = self.tablet(self.cs)
        for path in ("/api/products", "/api/orders", "/api/cs-slips/pending",
                     "/api/shifts/current", "/api/stock-documents", "/api/settings"):
            with self.subTest(path=path):
                self.assertEqual(client.get(path).status_code, 200, path)

    def test_read_only_posts_and_sign_out_pass(self):
        client, _ = self.tablet(self.cs)
        response = client.post("/api/suggestions", {"items": []}, format="json")
        self.assertNotEqual(response.status_code, 403, response.content)
        self.assertEqual(client.post("/api/auth/logout").status_code, 200)

    def test_sign_in_tells_the_app_the_branch_is_cs(self):
        _, body = self.tablet(self.cs)
        self.assertIs(body["branch"]["is_cs"], True)
        _, body = self.tablet(self.shop)
        self.assertIs(body["branch"]["is_cs"], False)

    # ── other branches and other callers are untouched ─────────────────────
    def test_a_normal_branch_can_still_write(self):
        client, _ = self.tablet(self.shop, "admin")
        response = client.post("/api/shifts/open", {"opening_cash": 0}, format="json")
        self.assertIn(response.status_code, (200, 201), response.content)
        response = client.post("/api/customers", {"name": "Somchai", "phone": "0822222222"},
                               format="json")
        self.assertIn(response.status_code, (200, 201), response.content)

    def test_an_unknown_token_gets_the_usual_401(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer not-a-token")
        self.assertEqual(client.post("/api/orders", {"items": []}, format="json").status_code, 401)

