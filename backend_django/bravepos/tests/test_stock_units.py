"""Buying units on stock in: Dry-Ice is stocked in Piece and bought in KG,
1 KG = 4 Piece, so receiving 2 KG adds 8.  Test branches only
(``dry_ice.enabled_for``).

Run:
    python manage.py test bravepos.tests.test_stock_units \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bravepos import stock_units
from bravepos.models import (
    Branch, BranchSession, Product, ProductStockUnit, Staff, StockDocument,
    StockDocumentItem, StockInReason, StockMovement, Unit,
)
from bravepos.tests.test_user_management_and_audit import make_user, sign_in

from .factories import make_product


def _branch(name, is_test):
    return Branch.objects.create(name=name, active=True, is_test=is_test)


class DryIceCase(TestCase):
    def setUp(self):
        self.piece = Unit.objects.create(name="Piece")
        self.kg = Unit.objects.create(name="KG")
        self.box = Unit.objects.create(name="BOX")
        self.test = _branch("Test Branch", True)
        self.ice = make_product(self.test, name="Dry-Ice", stock=10)
        self.ice.unit = self.piece
        self.ice.save()
        self.kg_row = ProductStockUnit.objects.create(product=self.ice, unit=self.kg, factor=4)

    def _till(self, branch):
        staff = Staff.objects.create(name=f"Cashier {branch.name}", role="admin")
        staff.branches.add(branch)
        return BranchSession.objects.create(
            branch=branch, staff=staff, token=f"tok-{branch.pk}").token

    def _post_till(self, token, items, **extra):
        return self.client.post("/api/stock-documents", {"type": "in", "items": items, **extra},
                                content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {token}")


class ToBaseTests(DryIceCase):
    def test_own_unit_is_unchanged(self):
        self.assertEqual(stock_units.to_base(self.ice, "", Decimal("3"), Decimal("50")),
                         (Decimal("3"), Decimal("50"), {}))
        self.assertEqual(stock_units.to_base(self.ice, None, 3), (3, None, {}))

    def test_two_kg_is_eight_pieces_and_price_per_piece(self):
        qty, price, snap = stock_units.to_base(self.ice, str(self.kg.id), "2", "200")
        self.assertEqual((qty, price), (8, Decimal("50.00")))
        self.assertEqual(snap, {"entry_unit": "KG", "entry_qty": Decimal(2),
                                "entry_factor": 4, "entry_price": Decimal("200")})

    def test_price_is_rounded_to_satang_and_none_stays_none(self):
        _q, price, _s = stock_units.to_base(self.ice, self.kg.id, 1, "10")
        self.assertEqual(price, Decimal("2.50"))
        _q, price, _s = stock_units.to_base(self.ice, self.kg.id, 1, "1")
        self.assertEqual(price, Decimal("0.25"))
        ProductStockUnit.objects.create(product=self.ice, unit=self.box, factor=3)
        _q, price, _s = stock_units.to_base(self.ice, self.box.id, 1, "10")
        self.assertEqual(price, Decimal("3.33"))
        _q, price, snap = stock_units.to_base(self.ice, self.kg.id, 1)
        self.assertIsNone(price)
        self.assertIsNone(snap["entry_price"])

    def test_part_packages_are_refused(self):
        for bad in ("1.5", "0", "-1", "", None, "abc"):
            with self.subTest(qty=bad):
                with self.assertRaises(stock_units.StockUnitError):
                    stock_units.to_base(self.ice, self.kg.id, bad)
        with self.assertRaisesMessage(stock_units.StockUnitError, "Enter whole KG packages (1, 2, 3)"):
            stock_units.to_base(self.ice, self.kg.id, "1.5")
        self.assertEqual(stock_units.to_base(self.ice, self.kg.id, "3.00")[0], 12)

    def test_unknown_unit_is_refused(self):
        with self.assertRaisesMessage(stock_units.StockUnitError, "BOX is not a buying unit of Dry-Ice"):
            stock_units.to_base(self.ice, self.box.id, 1)
        with self.assertRaises(stock_units.StockUnitError):
            stock_units.to_base(self.ice, "not-a-uuid", 1)

    def test_helpers(self):
        ProductStockUnit.objects.create(product=self.ice, unit=self.box, factor=20)
        self.assertEqual(stock_units.buy_units(self.ice), [
            {"unit_id": str(self.kg.id), "unit": "KG", "factor": 4},
            {"unit_id": str(self.box.id), "unit": "BOX", "factor": 20},
        ])
        self.assertEqual(stock_units.entry_text("KG", Decimal("2.00"), Decimal("8.00"), "Piece"),
                         "2 KG (= 8 Piece)")
        self.assertEqual(stock_units.entry_text("", 2, 8, "Piece"), "")


class TillStockInTests(DryIceCase):
    def test_two_kg_adds_eight_and_keeps_the_snapshot(self):
        token = self._till(self.test)
        res = self._post_till(token, [{
            "product_id": str(self.ice.id), "product_name": "Dry-Ice",
            "entry_unit_id": str(self.kg.id), "entry_qty": 2, "qty": 999,
            "price": "200", "total": "400",
        }])
        self.assertEqual(res.status_code, 201, res.content)
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 18)
        it = StockDocumentItem.objects.get()
        self.assertEqual((it.qty, it.price, it.total), (Decimal(8), Decimal("50"), Decimal("400")))
        self.assertEqual((it.entry_unit, it.entry_qty, it.entry_factor, it.entry_price),
                         ("KG", Decimal(2), 4, Decimal("200")))
        self.assertEqual(StockMovement.objects.get(product=self.ice).qty, 8)
        line = res.json()["items"][0]
        self.assertEqual((line["entry_unit"], line["entry_factor"]), ("KG", 4))
        self.assertEqual(Decimal(line["entry_qty"]), 2)

    def test_part_kg_is_refused_and_nothing_moves(self):
        token = self._till(self.test)
        res = self._post_till(token, [{
            "product_id": str(self.ice.id), "entry_unit_id": str(self.kg.id),
            "entry_qty": "1.5", "qty": 6}])
        self.assertEqual(res.status_code, 400)
        self.assertIn("Enter whole KG packages", res.json()["detail"])
        res = self._post_till(token, [{
            "product_id": str(self.ice.id), "entry_unit_id": str(self.box.id),
            "entry_qty": 1, "qty": 1}])
        self.assertEqual(res.status_code, 400)
        self.assertIn("not a buying unit", res.json()["detail"])
        self.assertFalse(StockDocument.objects.exists())
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 10)

    def test_old_payload_is_unchanged(self):
        token = self._till(self.test)
        res = self._post_till(token, [{"product_id": str(self.ice.id), "qty": 3,
                                       "price": "50", "total": "150"}])
        self.assertEqual(res.status_code, 201)
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 13)
        it = StockDocumentItem.objects.get()
        self.assertEqual((it.qty, it.entry_unit, it.entry_qty, it.entry_factor),
                         (Decimal(3), "", None, None))

    def test_branch_without_buying_units_ignores_entry_fields(self):
        shop = _branch("Silom", False)
        ice = make_product(shop, name="Dry-Ice", stock=10)
        ProductStockUnit.objects.create(product=ice, unit=self.kg, factor=4)
        res = self._post_till(self._till(shop), [{
            "product_id": str(ice.id), "entry_unit_id": str(self.kg.id), "entry_qty": 2, "qty": 2}])
        self.assertEqual(res.status_code, 201)
        ice.refresh_from_db()
        self.assertEqual(ice.stock, 12)
        self.assertEqual(StockDocumentItem.objects.get().entry_unit, "")

    def test_stock_out_ignores_entry_fields(self):
        token = self._till(self.test)
        res = self.client.post("/api/stock-documents", {
            "type": "out", "reason": "Expired",
            "items": [{"product_id": str(self.ice.id), "entry_unit_id": str(self.kg.id),
                       "entry_qty": 2, "qty": 1}]},
            content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertEqual(res.status_code, 201)
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 9)

    def test_double_tap_matches_on_the_converted_qty(self):
        token = self._till(self.test)
        line = {"product_id": str(self.ice.id), "entry_unit_id": str(self.kg.id),
                "entry_qty": 2, "qty": 8, "price": "200"}
        first = self._post_till(token, [line])
        second = self._post_till(token, [dict(line, qty=2)])
        self.assertEqual((first.status_code, second.status_code), (201, 200))
        self.assertEqual(StockDocument.objects.count(), 1)
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 18)


class ProductApiTests(DryIceCase):
    def test_test_branch_till_gets_buy_units(self):
        res = self.client.get("/api/products", HTTP_AUTHORIZATION=f"Bearer {self._till(self.test)}")
        row = next(p for p in res.json() if p["name"] == "Dry-Ice")
        self.assertEqual(row["unit_name"], "Piece")
        self.assertEqual(row["buy_units"], [{"unit_id": str(self.kg.id), "unit": "KG", "factor": 4}])

    def test_other_branch_gets_none(self):
        shop = _branch("Silom", False)
        ice = make_product(shop, name="Dry-Ice")
        ice.unit = self.piece
        ice.save()
        ProductStockUnit.objects.create(product=ice, unit=self.kg, factor=4)
        res = self.client.get("/api/products", HTTP_AUTHORIZATION=f"Bearer {self._till(shop)}")
        row = next(p for p in res.json() if p["name"] == "Dry-Ice")
        self.assertEqual((row["unit_name"], row["buy_units"]), ("Piece", []))

    def test_product_list_does_not_query_per_product(self):
        for i in range(5):
            p = make_product(self.test, name=f"Ice {i}")
            ProductStockUnit.objects.create(product=p, unit=self.kg, factor=4)
        token = self._till(self.test)
        self.client.get("/api/products", HTTP_AUTHORIZATION=f"Bearer {token}")
        with self.assertNumQueries(5):
            self.client.get("/api/products", HTTP_AUTHORIZATION=f"Bearer {token}")


class BackofficeStockInTests(DryIceCase):
    def setUp(self):
        super().setUp()
        StockInReason.objects.create(branch=self.test, name="Shop Supply", active=True)
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))

    def _url(self, branch=None):
        return reverse("backoffice:stock_in_new") + f"?branch={(branch or self.test).id}"

    def test_form_offers_the_buying_units(self):
        page = self.client.get(self._url())
        self.assertContains(page, '"buy_units": [{"unit_id": "%s", "unit": "KG", "factor": 4}]' % self.kg.id)
        self.assertContains(page, '"unit": "Piece"')

    def test_two_kg_adds_eight(self):
        pop = make_product(self.test, name="Choco Gems Pop", stock=5)
        res = self.client.post(self._url(), {
            "product_id": [str(self.ice.id), str(pop.id)], "qty": ["2", "3"],
            "price": ["200", "15"], "unit": [str(self.kg.id), ""], "reason": "Shop Supply"})
        doc = StockDocument.objects.get(type="in")
        self.assertRedirects(res, reverse("backoffice:stock_in_document", args=[doc.id]))
        self.ice.refresh_from_db()
        pop.refresh_from_db()
        self.assertEqual((self.ice.stock, pop.stock), (18, 8))
        it = doc.items.get(product=self.ice)
        self.assertEqual((it.qty, it.price, it.total, it.entry_unit, it.entry_qty, it.entry_price),
                         (Decimal(8), Decimal("50"), Decimal("400"), "KG", Decimal(2), Decimal("200")))
        self.assertEqual(doc.total, Decimal("445"))
        page = self.client.get(reverse("backoffice:stock_in_document", args=[doc.id]))
        self.assertContains(page, "2 KG (= 8 Piece)")

    def test_part_kg_comes_back_with_the_unit_kept(self):
        res = self.client.post(self._url(), {
            "product_id": [str(self.ice.id)], "qty": ["1.5"], "price": ["200"],
            "unit": [str(self.kg.id)], "reason": "Shop Supply"})
        self.assertContains(res, "Enter whole KG packages (1, 2, 3)")
        self.assertContains(res, '"unit": "%s"' % self.kg.id)
        self.assertFalse(StockDocument.objects.exists())

    def test_old_form_without_units_still_saves(self):
        self.client.post(self._url(), {"product_id": [str(self.ice.id)], "qty": ["3"],
                                       "price": ["50"], "reason": "Shop Supply"})
        self.ice.refresh_from_db()
        self.assertEqual(self.ice.stock, 13)

    def test_branch_without_buying_units_ignores_unit(self):
        shop = _branch("Silom", False)
        StockInReason.objects.create(branch=shop, name="Shop Supply", active=True)
        ice = make_product(shop, name="Dry-Ice", stock=10)
        ProductStockUnit.objects.create(product=ice, unit=self.kg, factor=4)
        self.client.post(self._url(shop), {"product_id": [str(ice.id)], "qty": ["2"],
                                           "price": ["50"], "unit": [str(self.kg.id)],
                                           "reason": "Shop Supply"})
        ice.refresh_from_db()
        self.assertEqual(ice.stock, 12)
        self.assertNotContains(self.client.get(self._url(shop)), '"buy_units"')


class ProductFormTests(DryIceCase):
    def setUp(self):
        super().setUp()
        self.other_test = _branch("Test Branch 2", True)
        self.shop = _branch("Silom", False)
        self.ice.barcode = "DI-1"
        self.ice.save()
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))

    def _edit(self, product=None, **extra):
        product = product or self.ice
        data = {"name": product.name, "price": "10", "barcode": product.barcode or "X1",
                "unit": str(product.unit_id or ""), **extra}
        return self.client.post(reverse("backoffice:product_detail", args=[product.id])
                                + f"?branch={product.branch_id}", data)

    def test_page_shows_the_block_at_test_branches_only(self):
        page = self.client.get(reverse("backoffice:product_detail", args=[self.ice.id]))
        self.assertContains(page, "Buying units")
        shop_ice = make_product(self.shop, name="Shop Ice")
        page = self.client.get(reverse("backoffice:product_detail", args=[shop_ice.id]))
        self.assertNotContains(page, 'name="buy_units_posted"')

    def test_save_replaces_the_rows(self):
        res = self._edit(buy_units_posted="1", buy_unit=[str(self.box.id)], buy_factor=["20"])
        self.assertEqual(res.status_code, 302)
        self.assertEqual(list(self.ice.stock_units.values_list("unit__name", "factor")), [("BOX", 20)])
        self._edit(buy_units_posted="1")
        self.assertFalse(self.ice.stock_units.exists())

    def test_a_form_without_the_block_leaves_the_rows(self):
        self._edit()
        self.assertEqual(self.ice.stock_units.count(), 1)

    def test_validation(self):
        cases = [
            ({"buy_unit": [str(self.kg.id)], "buy_factor": ["1"]}, "a whole number of 2 or more"),
            ({"buy_unit": [str(self.kg.id)], "buy_factor": ["2.5"]}, "a whole number of 2 or more"),
            ({"buy_unit": [str(self.piece.id)], "buy_factor": ["4"]}, "the product&#x27;s own unit"),
            ({"buy_unit": [str(self.kg.id), str(self.kg.id)], "buy_factor": ["4", "5"]},
             "KG is listed twice"),
            ({"buy_unit": [""], "buy_factor": ["4"]}, "Choose a unit for every buying unit row"),
            ({"unit": "", "buy_unit": [str(self.kg.id)], "buy_factor": ["4"]},
             "Choose the product&#x27;s own unit"),
        ]
        for extra, message in cases:
            with self.subTest(message=message):
                res = self._edit(buy_units_posted="1", **extra)
                self.assertContains(res, message)
                self.assertEqual(list(self.ice.stock_units.values_list("factor", flat=True)), [4])

    def test_branch_without_buying_units_never_touches_them(self):
        shop_ice = make_product(self.shop, name="Shop Ice")
        shop_ice.unit = self.piece
        shop_ice.barcode = "SI-1"
        shop_ice.save()
        ProductStockUnit.objects.create(product=shop_ice, unit=self.kg, factor=4)
        res = self._edit(shop_ice, buy_units_posted="1")
        self.assertEqual(res.status_code, 302)
        self.assertEqual(shop_ice.stock_units.count(), 1)

    def test_sync_copies_them_to_the_other_test_branch(self):
        twin = make_product(self.other_test, name="Dry-Ice")
        twin.unit = self.piece
        twin.save()
        res = self._edit(sync_all="1", buy_units_posted="1",
                         buy_unit=[str(self.kg.id), str(self.box.id)], buy_factor=["4", "20"])
        self.assertEqual(res.status_code, 302)
        self.assertEqual(sorted(twin.stock_units.values_list("unit__name", "factor")),
                         [("BOX", 20), ("KG", 4)])
        # Real shops never get them (product_branches keeps a test product at
        # the test branches; buying units also need both ends enabled).
        self.assertFalse(ProductStockUnit.objects.filter(product__branch=self.shop).exists())

    def test_sync_with_only_buying_units_changed_still_reaches_the_copy(self):
        twin = make_product(self.other_test, name="Dry-Ice")
        twin.unit = self.piece
        twin.save()
        from bravepos import catalog
        report = catalog.fanout_product(self.ice)
        self.assertEqual(report["updated"], ["Test Branch 2"])
        self.assertEqual(list(twin.stock_units.values_list("unit__name", "factor")), [("KG", 4)])
        self.assertEqual(catalog.fanout_product(self.ice)["unchanged"], ["Test Branch 2"])

    def test_new_product_copies_them(self):
        url = reverse("backoffice:product_new") + f"?branch={self.test.id}"
        res = self.client.post(url, {
            "name": "Dry-Ice Block", "price": "50", "barcode": "DIB-1", "unit": str(self.piece.id),
            "buy_units_posted": "1", "buy_unit": [str(self.kg.id)], "buy_factor": ["4"],
            "on_sale_everywhere": "1"})
        self.assertEqual(res.status_code, 302)
        for branch in (self.test, self.other_test):
            p = Product.objects.get(branch=branch, name="Dry-Ice Block")
            self.assertEqual(list(p.stock_units.values_list("unit__name", "factor")), [("KG", 4)])
