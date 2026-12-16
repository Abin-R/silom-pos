"""Backoffice Stock in / Stock out reports: a document list and a per-product
roll-up of the same documents, each with a CSV export."""
from __future__ import annotations

import csv
import io
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bravepos.models import BranchSession, Category, Settings, Staff, Unit

from .factories import make_branch, make_product


class StockReportTests(TestCase):
    def setUp(self):
        Settings.objects.get_or_create(id="shop")
        password = "correct-horse-battery"
        admin = Staff(name="Bo", username="bo", email="bo@therollingpinn.com",
                      role="admin", active=True, backoffice_access=True)
        admin.set_password(password)
        admin.save()
        self.branch = make_branch(name="Paragon")
        self.cookie = make_product(self.branch, name="Confetti Cookie", stock=50)
        self.cookie.barcode = "38022"
        self.cookie.unit = Unit.objects.create(name="ชิ้น", branch=self.branch)
        self.cookie.save()
        self.cake = make_product(self.branch, name="Mochi Cake", stock=5)

        staff = Staff.objects.create(name="Nok", email="nok@test.local",
                                     password_hash="x", role="admin")
        staff.branches.add(self.branch)
        self.token = BranchSession.objects.create(
            token="tk3" * 12, branch=self.branch, staff=staff).token
        self.client.post(reverse("backoffice:login"),
                         {"username": "bo", "password": password})

    def _doc(self, type_, lines, **extra):
        res = self.client.post("/api/stock-documents", {
            "type": type_, **extra,
            "items": [{"product_id": str(p.id), "product_name": p.name,
                       "barcode": p.barcode, "qty": qty, "price": "10.00",
                       "discount": str(disc), "total": str(10 * qty - disc)}
                      for p, qty, disc in lines],
        }, content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.token}")
        self.assertEqual(res.status_code, 201, res.content)
        return res.json()

    def _get(self, name, **params):
        params.setdefault("branch", str(self.branch.id))
        res = self.client.get(reverse(f"backoffice:{name}"), params)
        self.assertEqual(res.status_code, 200)
        return res

    def _csv(self, name, **params):
        res = self._get(name, **params)
        self.assertIn("text/csv", res["Content-Type"])
        return list(csv.reader(io.StringIO(res.content.decode("utf-8-sig"))))

    def test_documents_view_lists_only_its_direction(self):
        doc_in = self._doc("in", [(self.cookie, 24, 0)], vendor="Bakery Co", ref_no="PO-7")
        doc_out = self._doc("out", [(self.cake, 2, 0)], reason="Expired")

        page = self._get("stock_in")
        self.assertContains(page, doc_in["document_no"])
        self.assertContains(page, "Bakery Co")
        self.assertNotContains(page, doc_out["document_no"])

        page = self._get("stock_out")
        self.assertContains(page, doc_out["document_no"])
        self.assertContains(page, "Expired")
        self.assertNotContains(page, doc_in["document_no"])

    def test_documents_search_by_field(self):
        self._doc("in", [(self.cookie, 1, 0)], vendor="Bakery Co")
        self._doc("in", [(self.cake, 1, 0)], vendor="Dairy Farm")
        page = self._get("stock_in", field="party", q="dairy")
        self.assertContains(page, "Dairy Farm")
        self.assertNotContains(page, "Bakery Co")

    def test_product_view_sums_lines_across_documents(self):
        self._doc("in", [(self.cookie, 24, 0), (self.cake, 3, 0)])
        self._doc("in", [(self.cookie, 6, 5)])
        rows = self._csv("stock_in_export", view="products")
        header = rows.index(["#", "Barcode", "Product Name", "Unit", "Document Qty.",
                             "Quantity", "Total Discount", "Total"])
        body = {r[2]: r for r in rows[header + 1:-1]}
        self.assertEqual(body["Confetti Cookie"][1:], ["38022", "Confetti Cookie", "ชิ้น",
                                                      "2", "30", "5.00", "295.00"])
        self.assertEqual(body["Mochi Cake"][4:6], ["1", "3"])
        self.assertEqual(rows[-1][5:], ["33", "5.00", "325.00"])

    def test_product_view_page_and_sorts_render(self):
        self._doc("out", [(self.cookie, 4, 0)], reason="Damaged")
        for sort in ("name", "newest", "price", "onhand"):
            with self.subTest(sort=sort):
                self.assertContains(self._get("stock_out", view="products", sort=sort),
                                    "Confetti Cookie")

    def test_product_view_breaks_each_product_down_by_document(self):
        first = self._doc("in", [(self.cookie, 24, 0), (self.cake, 3, 0)], vendor="Bakery Co")
        second = self._doc("in", [(self.cookie, 6, 5)], vendor="Dairy Farm")
        res = self._get("stock_in", view="products")
        cookie = next(r for r in res.context["rows"] if r["name"] == "Confetti Cookie")
        self.assertEqual(cookie["doc_count"], 2)
        # Newest first, each with only this product's share of the document.
        self.assertEqual(
            [(d["document_no"], d["party"], d["qty"], d["discount"], d["total"])
             for d in cookie["documents"]],
            [(second["document_no"], "Dairy Farm", 6, 5, 55),
             (first["document_no"], "Bakery Co", 24, 0, 240)])
        self.assertEqual(sum(d["qty"] for d in cookie["documents"]), cookie["qty"])
        # Sent as plain data for the page's products, drawn only when one is
        # opened; each entry links to its document.
        i = list(res.context["rows"]).index(cookie)
        data = res.context["product_docs"]
        self.assertEqual(data["shares"][i],
                         [[second["id"], 6.0, 5.0, 55.0], [first["id"], 24.0, 0.0, 240.0]])
        self.assertEqual(data["docs"][first["id"]][0], first["document_no"])
        self.assertEqual(data["docs"][second["id"]][2], "Dairy Farm")
        # A document holding two of the page's products is sent once.
        self.assertEqual(len(data["docs"]), 2)
        html = res.content.decode()
        self.assertIn('id="product-docs"', html)
        self.assertNotIn('<td class="money nowrap"', html)  # no table built on the server

    def test_product_breakdown_adds_no_queries(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        def count():
            with CaptureQueriesContext(connection) as q:
                self._get("stock_in", view="products")
            return len(q)
        self._doc("in", [(self.cookie, 1, 0)])
        count()  # the first visit also saves the picked branch to the session
        one = count()
        for n in range(2, 6):  # different quantities: identical documents are refused
            self._doc("in", [(self.cookie, n, 0), (self.cake, 1, 0)])
        self.assertEqual(count(), one)

    def test_product_view_survives_a_deleted_product(self):
        self._doc("out", [(self.cake, 2, 0)], reason="Expired")
        self.cake.delete()
        self.assertContains(self._get("stock_out", view="products"), "Mochi Cake")

    def test_documents_export(self):
        doc = self._doc("out", [(self.cake, 2, 0)], reason="Expired", receiver="Staff meal")
        rows = self._csv("stock_out_export")
        self.assertIn(["Created", "Document No.", "Ref. No.", "Receiver", "Reason",
                       "Lines", "Total", "Created by", "Note"], rows)
        self.assertEqual(rows[-1][1:6], [doc["document_no"], "", "Staff meal", "Expired", "1"])

    def test_scoped_to_the_selected_branch(self):
        doc = self._doc("in", [(self.cookie, 1, 0)])
        other = make_branch(name="Central World")
        self.assertNotContains(self._get("stock_in", branch=str(other.id)), doc["document_no"])

    # ── Category filter ─────────────────────────────────────────────────
    def _bakery(self):
        """Move the cake into its own category; the cookie stays in Drinks."""
        self.cake.category = Category.objects.create(
            branch=self.branch, name="Cakes & Pies", order=2)
        self.cake.save()

    def test_category_keeps_only_documents_holding_it(self):
        self._bakery()
        for type_, page in (("in", "stock_in"), ("out", "stock_out")):
            with self.subTest(type=type_):
                extra = {"reason": "Expired"} if type_ == "out" else {}
                cookies = self._doc(type_, [(self.cookie, 4, 0)], **extra)
                mixed = self._doc(type_, [(self.cookie, 1, 0), (self.cake, 2, 5)], **extra)
                res = self._get(page, category="Cakes & Pies")
                self.assertContains(res, mixed["document_no"])
                self.assertNotContains(res, cookies["document_no"])
                # Only the cake's line counts, not the whole document.
                self.assertEqual([(d.line_count, d.line_total) for d in res.context["rows"]],
                                 [(1, Decimal("15.00"))])
                self.assertEqual(res.context["doc_count"], 1)
                self.assertEqual(res.context["doc_value"], Decimal("15.00"))

    def test_without_a_category_the_whole_document_counts(self):
        self._bakery()
        self._doc("in", [(self.cookie, 1, 0), (self.cake, 2, 5)])
        res = self._get("stock_in")
        self.assertEqual([(d.line_count, d.line_total) for d in res.context["rows"]],
                         [(2, res.context["rows"][0].total)])
        self.assertEqual(res.context["doc_value"], res.context["rows"][0].total)

    def test_category_filters_the_product_view(self):
        self._bakery()
        self._doc("out", [(self.cookie, 1, 0), (self.cake, 2, 5)], reason="Expired")
        res = self._get("stock_out", view="products", category="Cakes & Pies")
        self.assertEqual([r["name"] for r in res.context["rows"]], ["Mochi Cake"])
        self.assertEqual(res.context["value_total"], Decimal("15.00"))

    def test_category_filters_both_exports(self):
        self._bakery()
        self._doc("in", [(self.cookie, 4, 0)])
        mixed = self._doc("in", [(self.cookie, 1, 0), (self.cake, 2, 5)])
        rows = self._csv("stock_in_export", category="Cakes & Pies")
        self.assertIn(["Category", "Cakes & Pies"], rows)
        header = next(i for i, r in enumerate(rows) if r[:1] == ["Created"])
        self.assertEqual(rows[header][5:7], ["Category lines", "Category total"])
        self.assertEqual([(r[1], r[5], r[6]) for r in rows[header + 1:]],
                         [(mixed["document_no"], "1", "15.00")])
        rows = self._csv("stock_in_export", view="products", category="Cakes & Pies")
        self.assertEqual(rows[-1][5:], ["2", "5.00", "15.00"])

    def test_category_survives_export_paging_and_the_view_switch(self):
        self._bakery()
        res = self._get("stock_in", category="Cakes & Pies")
        self.assertIn("category=Cakes+%26+Pies", res.context["qs"])
        self.assertContains(res, '<option value="Cakes &amp; Pies" selected>')

    def test_category_the_branch_does_not_have_is_ignored(self):
        self._bakery()
        doc = self._doc("in", [(self.cookie, 1, 0)])
        res = self._get("stock_in", category="Nope")
        self.assertEqual(res.context["category"], "")
        self.assertContains(res, doc["document_no"])

    def test_category_choices_are_the_branchs_own(self):
        self._bakery()
        other = make_branch(name="Central World")
        Category.objects.create(branch=other, name="Wine")
        self.assertEqual(self._get("stock_in").context["categories"],
                         ["Drinks", "Cakes & Pies"])

    def test_document_row_links_to_a_read_only_view_of_its_lines(self):
        doc = self._doc("in", [(self.cookie, 24, 5), (self.cake, 3, 0)],
                        vendor="Bakery Co", ref_no="PO-7", note="Morning delivery")
        url = reverse("backoffice:stock_in_document", args=[doc["id"]])
        self.assertContains(self._get("stock_in"), url)

        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        for text in (doc["document_no"], "Bakery Co", "PO-7", "Morning delivery",
                     "Confetti Cookie", "38022", "ชิ้น", "Mochi Cake", "235.00"):
            self.assertContains(page, text)
        # View only: nothing in the page body is editable. (The shared layout's
        # sign-out form is the one <form> outside <main>.)
        body = page.content.decode().split('<main class="body">', 1)[1]
        for tag in ("<input", "<textarea", "<select", "<form"):
            self.assertNotIn(tag, body)

    def test_document_view_only_serves_its_own_direction(self):
        doc = self._doc("out", [(self.cake, 2, 0)], reason="Expired")
        self.assertEqual(self.client.get(
            reverse("backoffice:stock_in_document", args=[doc["id"]])).status_code, 404)
        page = self.client.get(reverse("backoffice:stock_out_document", args=[doc["id"]]))
        self.assertContains(page, "Expired")

    def test_document_view_survives_a_deleted_product(self):
        doc = self._doc("out", [(self.cake, 2, 0)], reason="Expired")
        self.cake.delete()
        self.assertContains(self.client.get(
            reverse("backoffice:stock_out_document", args=[doc["id"]])), "Mochi Cake")
