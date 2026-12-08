"""Sync branches — the sections beyond products.

Products have their own suite (test_product_sync_page); this covers
categories, stock-in and stock-out types, payment types, promotions, add-ons, choosing sections, and the old
Catalogue address.

Run:
    python manage.py test bravepos.tests.test_branch_sync_page \\
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bravepos.models import (
    Category, DiscountType, ParentCategory, PaymentType, Product, Staff, StockInReason,
    StockOutReason,
)

from .factories import make_branch, make_product


class BranchSyncPageTests(TestCase):
    def setUp(self):
        self.source = make_branch(name="BIO HOUSE")
        self.target = make_branch(name="Silom")
        self.other = make_branch(name="test branch")

        boss = Staff(name="Boss", username="boss", email="boss@example.com",
                     role="admin", active=True, backoffice_access=True)
        boss.set_password("correct-horse-battery")
        boss.save()
        self.client.post(reverse("backoffice:login"), {
            "username": "boss", "password": "correct-horse-battery"})
        self.url = reverse("backoffice:branch_sync")

    def params(self, *sections, targets=None):
        return {
            "source": str(self.source.id),
            "targets": [str(b.id) for b in (targets or [self.target])],
            "sections": list(sections),
            "picked": "1",
        }

    def sync(self, *sections, **kw):
        return self.client.post(self.url, self.params(*sections, **kw), follow=True)

    # ── Page ────────────────────────────────────────────────────────────
    def test_the_sidebar_links_the_page_and_catalogue_has_no_button(self):
        res = self.client.get(reverse("backoffice:product_list"))
        self.assertContains(res, self.url)
        self.assertNotContains(res, "Sync to branch")

    def test_the_old_catalogue_address_lands_here_with_products_ticked(self):
        res = self.client.get(reverse("backoffice:product_sync"),
                              {"source": str(self.source.id)})
        self.assertEqual(res.status_code, 301)
        self.assertIn(self.url, res["Location"])
        self.assertIn("sections=products", res["Location"])

    def test_ticking_a_box_does_not_reload_the_page(self):
        # A reload per tick redrew the page without the ticks made while it
        # loaded; only the Copy from radio and the button submit now.
        res = self.client.get(self.url, self.params("products", targets=[self.target, self.other]))
        html = res.content.decode()
        for name in ("targets", "sections"):
            boxes = re.findall(r'<input type="checkbox" name="%s"[^>]*>' % name, html)
            self.assertTrue(boxes)
            self.assertFalse([b for b in boxes if "onchange" in b], name)
        self.assertEqual(len(re.findall(r'name="targets" value="[^"]+"\s+checked', html)), 2)
        self.assertIn('id="previewBtn"', html)
        self.assertIn('id="syncBtn"', html)
        self.assertIn('id="tickAll"', html)
        # The top Sync posts the same form as the one under the preview.
        self.assertIn('form="syncForm" class="btn btn-blue" id="syncTopBtn"', html)
        self.assertIn('id="syncForm"', html)

    def test_no_top_sync_button_without_a_preview(self):
        res = self.client.get(self.url)
        self.assertNotContains(res, 'id="syncTopBtn"')
        self.assertNotContains(res, 'id="syncForm"')

    def test_first_visit_ticks_every_section(self):
        res = self.client.get(self.url)
        for label in ("Products", "Categories", "Promotions", "Stock-Out Dropdowns", "Stock-In Dropdowns",
                      "Payment Types"):
            self.assertContains(res, label)
        self.assertEqual(len(res.context["section_keys"]), 7)

    def test_an_unticked_section_writes_nothing(self):
        make_product(self.source, name="Brownie")
        Category.objects.create(branch=self.source, name="Empty shelf")
        self.sync("categories")
        self.assertTrue(Category.objects.filter(branch=self.target, name="Empty shelf").exists())
        self.assertFalse(Product.objects.filter(branch=self.target).exists())

    def test_nothing_ticked_writes_nothing(self):
        make_product(self.source, name="Brownie")
        self.sync()
        self.assertFalse(Product.objects.filter(branch=self.target).exists())

    # ── Categories ──────────────────────────────────────────────────────
    def test_an_empty_category_and_its_group_are_copied(self):
        group = ParentCategory.objects.create(branch=self.source, name="Cake")
        Category.objects.create(branch=self.source, name="Mini Cake",
                                parent_category=group, color="#ff0000")
        res = self.client.get(self.url, self.params("categories"))
        self.assertContains(res, "Mini Cake")
        self.assertFalse(Category.objects.filter(branch=self.target, name="Mini Cake").exists())

        self.sync("categories")
        copy = Category.objects.get(branch=self.target, name="Mini Cake")
        self.assertEqual(copy.color, "#ff0000")
        self.assertEqual(copy.parent_category.name, "Cake")
        self.assertEqual(copy.parent_category.branch, self.target)

    def test_a_category_only_the_target_has_is_left_alone(self):
        Category.objects.create(branch=self.target, name="Silom only")
        self.sync("categories")
        self.assertTrue(Category.objects.filter(branch=self.target, name="Silom only").exists())

    # ── Stock-out types ─────────────────────────────────────────────────
    def test_a_missing_stock_out_type_is_added_and_extras_survive(self):
        StockOutReason.objects.create(branch=self.source, name="Event", name_th="งาน")
        StockOutReason.objects.create(branch=self.target, name="Silom thing")
        res = self.client.get(self.url, self.params("stock_out"))
        self.assertContains(res, "Event")

        self.sync("stock_out")
        self.assertEqual(
            StockOutReason.objects.get(branch=self.target, name="Event").name_th, "งาน")
        self.assertTrue(StockOutReason.objects.filter(branch=self.target, name="Silom thing").exists())

    def test_a_hidden_stock_out_type_is_not_created_elsewhere(self):
        StockOutReason.objects.create(branch=self.source, name="Old", active=False)
        self.sync("stock_out")
        self.assertFalse(StockOutReason.objects.filter(branch=self.target, name="Old").exists())

    # ── Payment types (mirror: the target ends up identical) ────────────
    def set_payments(self, branch, *names, hidden=()):
        PaymentType.objects.filter(branch=branch).delete()
        for i, name in enumerate(names):
            PaymentType.objects.create(branch=branch, name=name, sort_order=i,
                                       active=name not in hidden)

    def payments(self, branch):
        return [(r.name, r.active) for r in PaymentType.objects.filter(branch=branch)]

    def test_payment_types_end_up_identical_in_the_same_order(self):
        # BIO HOUSE → test branch, as seen on prod: the target has the seven
        # defaults plus Grab; afterwards it has exactly BIO HOUSE's four.
        self.set_payments(self.source, "EDC", "Grab", "QR", "Brave Brand Co.,Ltd")
        self.set_payments(self.target, "EDC", "EDC Bangkok", "Brave Brand Co.,Ltd",
                          "Thai Dot Com Pay", "คนละครึ่ง", "EDC SCB", "QR", "Grab")
        res = self.client.get(self.url, self.params("payment_types"))
        self.assertContains(res, "EDC Bangkok")       # named as a delete
        self.assertContains(res, "Till order after sync")
        self.assertEqual(len(self.payments(self.target)), 8)   # a GET writes nothing

        res = self.sync("payment_types")
        self.assertEqual(self.payments(self.target), self.payments(self.source))
        self.assertContains(res, "4 deleted")
        self.assertEqual(len(self.payments(self.other)), 7)    # not ticked, untouched

    def test_a_hidden_payment_type_travels_hidden(self):
        self.set_payments(self.source, "EDC", "Old EDC", hidden=("Old EDC",))
        self.set_payments(self.target, "EDC")
        self.sync("payment_types")
        self.assertEqual(self.payments(self.target), [("EDC", True), ("Old EDC", False)])

    def test_payment_spelling_and_visibility_are_edited_not_duplicated(self):
        self.set_payments(self.source, "LINE MAN", "QR", hidden=("QR",))
        self.set_payments(self.target, "QR", "Line Man")
        before = {r.name.lower(): r.pk for r in PaymentType.objects.filter(branch=self.target)}
        self.sync("payment_types")
        self.assertEqual(self.payments(self.target), [("LINE MAN", True), ("QR", False)])
        after = {r.name.lower(): r.pk for r in PaymentType.objects.filter(branch=self.target)}
        self.assertEqual(before, after)   # same rows, edited in place

    def test_an_order_only_difference_is_previewed_and_fixed(self):
        self.set_payments(self.source, "EDC", "QR")
        self.set_payments(self.target, "QR", "EDC")
        res = self.client.get(self.url, self.params("payment_types"))
        self.assertContains(res, "Till order after sync")
        res = self.sync("payment_types")
        self.assertEqual(self.payments(self.target), [("EDC", True), ("QR", True)])
        self.assertContains(res, "Till order set to match")

    def test_payment_types_already_identical_say_so(self):
        self.set_payments(self.source, "EDC", "QR")
        self.set_payments(self.target, "EDC", "QR")
        res = self.client.get(self.url, self.params("payment_types"))
        self.assertNotContains(res, "Till order after sync")
        res = self.sync("payment_types")
        self.assertContains(res, "Payment Types: Silom already matched BIO HOUSE.")

    def test_unticked_payment_types_are_untouched(self):
        self.set_payments(self.source, "Grab")
        self.sync("stock_out")
        self.assertEqual(len(self.payments(self.target)), 7)

    # ── Stock-in types ──────────────────────────────────────────────────
    def test_stock_in_preview_lists_changes_without_writing(self):
        StockInReason.objects.create(branch=self.source, name="Shop Return", name_th="คืนสินค้า")
        self.target.stock_in_reasons.filter(name="Shop Supply").update(name_th="", active=False)
        before = list(StockInReason.objects.values().order_by("id"))
        res = self.client.get(self.url, self.params("stock_in"))
        self.assertContains(res, "Stock-In Dropdowns")
        self.assertContains(res, "Shop Return")
        self.assertContains(res, "Thai name")
        self.assertContains(res, "shown/hidden")
        self.assertEqual(res.context["section_keys"], ["stock_in"])
        self.assertEqual(before, list(StockInReason.objects.values().order_by("id")))

    def test_stock_in_sync_copies_missing_types_to_selected_branches_only(self):
        StockInReason.objects.create(branch=self.source, name="Shop Return", name_th="คืนสินค้า")
        local = StockInReason.objects.create(branch=self.target, name="Target only", sort_order=20)
        hidden = StockInReason.objects.create(branch=self.source, name="Old intake", active=False)
        inactive = make_branch(name="Inactive")
        inactive.active = False
        inactive.save()
        res = self.sync("stock_in", targets=[self.target, self.other, self.source, inactive])
        self.assertContains(res, "Stock-In Dropdowns")
        for branch in (self.target, self.other):
            copy = branch.stock_in_reasons.get(name="Shop Return")
            self.assertEqual(copy.name_th, "คืนสินค้า")
            self.assertTrue(copy.active)
            self.assertFalse(branch.stock_in_reasons.filter(name=hidden.name).exists())
        self.assertGreater(self.target.stock_in_reasons.get(name="Shop Return").sort_order, local.sort_order)
        self.assertFalse(inactive.stock_in_reasons.filter(name="Shop Return").exists())
        self.assertEqual(self.source.stock_in_reasons.filter(name="Shop Return").count(), 1)
        self.assertTrue(StockInReason.objects.filter(pk=local.pk).exists())

    def test_stock_in_sync_matches_names_and_updates_labels_and_visibility(self):
        src = StockInReason.objects.create(branch=self.source, name="Shop Return", name_th="คืนสินค้า", active=False)
        dest = StockInReason.objects.create(branch=self.target, name="shop return", name_th="old", sort_order=9)
        self.sync("stock_in")
        dest.refresh_from_db()
        self.assertEqual(dest.name, "shop return")
        self.assertEqual(dest.name_th, src.name_th)
        self.assertFalse(dest.active)
        self.assertEqual(dest.sort_order, 9)
        self.assertEqual(self.target.stock_in_reasons.filter(name__iexact=src.name).count(), 1)
        self.sync("stock_in")
        self.assertEqual(self.target.stock_in_reasons.filter(name__iexact=src.name).count(), 1)
        preview = self.client.get(self.url, self.params("stock_in")).context["previews"][0]["rows"][0]
        self.assertEqual(preview["adding"], [])
        self.assertEqual(preview["updating"], [])

    def test_unticked_stock_in_section_leaves_types_untouched(self):
        StockInReason.objects.create(branch=self.source, name="Source only", name_th="ต้นทาง")
        before = list(StockInReason.objects.values().order_by("id"))
        self.sync("stock_out")
        self.assertEqual(before, list(StockInReason.objects.values().order_by("id")))

    def test_stock_in_sync_does_not_change_stock_out_or_stock(self):
        product = make_product(self.target, stock=17)
        StockInReason.objects.create(branch=self.source, name="Shop Return", name_th="คืนสินค้า")
        before = list(StockOutReason.objects.values().order_by("id"))
        self.sync("stock_in")
        self.assertEqual(before, list(StockOutReason.objects.values().order_by("id")))
        product.refresh_from_db()
        self.assertEqual(product.stock, 17)

    def test_ambiguous_source_stock_in_names_are_reported_without_creates_or_edits(self):
        StockInReason.objects.create(branch=self.source, name="Return", name_th="หนึ่ง")
        StockInReason.objects.create(branch=self.source, name=" return ", name_th="สอง", active=False)
        dest = StockInReason.objects.create(branch=self.other, name="RETURN", name_th="เดิม")
        for branch in (self.target, self.other):
            before = list(branch.stock_in_reasons.values().order_by("id"))
            preview = self.client.get(self.url, self.params("stock_in", targets=[branch]))
            self.assertContains(preview, "duplicate type name")
            for _ in range(2):
                response = self.sync("stock_in", targets=[branch])
                self.assertContains(response, "Skipped 1 stock-in dropdowns")
                self.assertContains(response, "no changes applied")
                self.assertNotContains(response, f"already matched {self.source.name}")
            self.assertEqual(before, list(branch.stock_in_reasons.values().order_by("id")))
        dest.refresh_from_db()
        self.assertEqual(dest.name_th, "เดิม")

    def test_ambiguous_target_stock_in_names_are_left_untouched(self):
        StockInReason.objects.create(branch=self.source, name="Return", name_th="ต้นทาง")
        StockInReason.objects.create(branch=self.target, name="Return", name_th="หนึ่ง")
        StockInReason.objects.create(branch=self.target, name="return", name_th="สอง", active=False)
        before = list(self.target.stock_in_reasons.values().order_by("id"))
        for _ in range(2):
            self.assertContains(self.sync("stock_in"), "duplicate type name")
        self.assertEqual(before, list(self.target.stock_in_reasons.values().order_by("id")))

    # ── Promotions ──────────────────────────────────────────────────────
    def promo(self, branch=None, **kw):
        kw.setdefault("name", "Staff 20%")
        kw.setdefault("value", Decimal("20"))
        return DiscountType.objects.create(branch=branch or self.source, **kw)

    def test_a_running_promotion_is_copied_and_linked(self):
        dt = self.promo()
        self.sync("promotions")
        copy = DiscountType.objects.get(branch=self.target, name="Staff 20%")
        self.assertEqual(copy.group_id, dt.group_id)
        self.assertEqual(copy.code, dt.code)
        self.assertFalse(DiscountType.objects.filter(branch=self.other).exists())

    def test_a_second_sync_edits_the_copy_rather_than_adding_one(self):
        dt = self.promo()
        self.sync("promotions")
        dt.value = Decimal("25")
        dt.save()
        self.sync("promotions")
        copies = DiscountType.objects.filter(branch=self.target)
        self.assertEqual(copies.count(), 1)
        self.assertEqual(copies.get().value, Decimal("25"))

    def test_an_ended_promotion_does_not_travel(self):
        self.promo(end_date=timezone.localdate() - timedelta(days=1))
        self.sync("promotions")
        self.assertFalse(DiscountType.objects.filter(branch=self.target).exists())

    def test_a_paused_promotion_travels_paused(self):
        self.promo(active=False)
        self.sync("promotions")
        self.assertFalse(DiscountType.objects.get(branch=self.target).active)

    def test_the_targets_own_promotions_are_untouched(self):
        mine = self.promo(branch=self.target, name="Silom happy hour", value=Decimal("10"))
        same_name = self.promo(branch=self.target, value=Decimal("5"))
        self.promo()
        res = self.client.get(self.url, self.params("promotions"))
        self.assertContains(res, "already has its own promotion")

        self.sync("promotions")
        mine.refresh_from_db()
        same_name.refresh_from_db()
        self.assertEqual(mine.value, Decimal("10"))
        self.assertEqual(same_name.value, Decimal("5"))
        self.assertEqual(DiscountType.objects.filter(branch=self.target).count(), 2)

    def test_a_promotion_naming_a_missing_product_is_skipped_and_named(self):
        latte = make_product(self.source, name="Latte")
        dt = self.promo(applies_to=DiscountType.APPLIES_PRODUCTS)
        dt.products.set([latte])
        res = self.client.get(self.url, self.params("promotions"))
        self.assertContains(res, "doesn")
        self.assertContains(res, "Latte")

        res = self.sync("promotions")
        self.assertFalse(DiscountType.objects.filter(branch=self.target).exists())
        self.assertContains(res, "Skipped 1 promotions")

    def test_products_and_promotions_together_land_in_one_run(self):
        latte = make_product(self.source, name="Latte")
        dt = self.promo(applies_to=DiscountType.APPLIES_PRODUCTS)
        dt.products.set([latte])
        res = self.client.get(self.url, self.params("products", "promotions"))
        self.assertNotContains(res, "doesn")

        self.sync("products", "promotions")
        copy = DiscountType.objects.get(branch=self.target)
        self.assertEqual([p.branch_id for p in copy.products.all()], [self.target.id])

    def test_a_get_writes_nothing(self):
        self.promo()
        StockOutReason.objects.create(branch=self.source, name="Event")
        Category.objects.create(branch=self.source, name="Empty shelf")
        make_product(self.source, name="Brownie")
        self.set_payments(self.source, "Grab")
        before = (DiscountType.objects.count(), StockOutReason.objects.count(),
                  Category.objects.count(), Product.objects.count(),
                  PaymentType.objects.count())
        self.client.get(self.url, self.params("products", "categories", "stock_out",
                                              "payment_types", "promotions"))
        self.assertEqual(before, (DiscountType.objects.count(), StockOutReason.objects.count(),
                                  Category.objects.count(), Product.objects.count(),
                                  PaymentType.objects.count()))


class AddOnSyncTests(TestCase):
    """The Add-ons section: add-ons and their categories, linked to the
    target's own products."""

    params = BranchSyncPageTests.params
    sync = BranchSyncPageTests.sync

    def setUp(self):
        BranchSyncPageTests.setUp(self)
        from bravepos.models import AddOn, AddOnCategory
        self.AddOn, self.AddOnCategory = AddOn, AddOnCategory
        self.cake = make_product(self.source, name="Chocolate Cake", price="450.00", stock=10)
        self.sign = AddOn.objects.create(branch=self.source, name="Congrats sign",
                                         cost=10, price=50)
        self.card = AddOn.objects.create(branch=self.source, name="Postcard", price=30)
        self.cat = AddOnCategory.objects.create(branch=self.source, name="Cake message",
                                                min_select=1, max_select=1)
        self.cat.add_ons.set([self.sign, self.card])
        self.cat.products.set([self.cake])

    def test_preview_names_rows_and_writes_nothing(self):
        make_product(self.target, name="Chocolate Cake", price="450.00", stock=3)
        res = self.client.get(self.url, self.params("add_ons"))
        self.assertContains(res, "Congrats sign")
        self.assertContains(res, "Category Cake message")
        self.assertFalse(self.AddOn.objects.filter(branch=self.target).exists())
        self.assertFalse(self.AddOnCategory.objects.filter(branch=self.target).exists())

    def test_sync_copies_add_ons_and_links_the_targets_own_product(self):
        theirs = make_product(self.target, name="Chocolate Cake", price="450.00", stock=3)
        res = self.sync("add_ons")
        self.assertContains(res, "Add-ons: 3 added")
        cat = self.AddOnCategory.objects.get(branch=self.target, name="Cake message")
        self.assertEqual((cat.min_select, cat.max_select), (1, 1))
        self.assertEqual(sorted(cat.add_ons.values_list("name", flat=True)),
                         ["Congrats sign", "Postcard"])
        self.assertEqual(list(cat.products.all()), [theirs])
        self.assertEqual(self.AddOn.objects.get(branch=self.target, name="Congrats sign").price, 50)
        self.assertFalse(self.AddOn.objects.filter(branch=self.other).exists())
        theirs.refresh_from_db()
        self.assertEqual(theirs.stock, 3)

    def test_a_product_the_target_does_not_sell_is_named_and_left_unlinked(self):
        res = self.client.get(self.url, self.params("add_ons"))
        self.assertContains(res, "not linked to Chocolate Cake")
        self.sync("add_ons")
        cat = self.AddOnCategory.objects.get(branch=self.target, name="Cake message")
        self.assertFalse(cat.products.exists())

    def test_products_in_the_same_run_get_linked(self):
        res = self.client.get(self.url, self.params("products", "add_ons"))
        self.assertNotContains(res, "not linked to Chocolate Cake")
        self.sync("products", "add_ons")
        cat = self.AddOnCategory.objects.get(branch=self.target, name="Cake message")
        self.assertEqual(list(cat.products.values_list("name", flat=True)), ["Chocolate Cake"])

    def test_edits_travel_and_a_second_sync_matches(self):
        make_product(self.target, name="Chocolate Cake", price="450.00", stock=3)
        self.sync("add_ons")
        self.sign.price = 60
        self.sign.save()
        res = self.client.get(self.url, self.params("add_ons"))
        self.assertContains(res, "Congrats sign — price")
        self.sync("add_ons")
        self.assertEqual(self.AddOn.objects.get(branch=self.target, name="Congrats sign").price, 60)
        res = self.client.get(self.url, self.params("add_ons"))
        self.assertContains(res, "already matches")

    def test_a_switched_off_add_on_is_not_created_and_target_extras_survive(self):
        self.AddOn.objects.create(branch=self.source, name="Old ribbon", price=5, active=False)
        self.AddOn.objects.create(branch=self.target, name="Their own", price=5)
        self.sync("add_ons")
        self.assertFalse(self.AddOn.objects.filter(branch=self.target, name="Old ribbon").exists())
        self.assertTrue(self.AddOn.objects.filter(branch=self.target, name="Their own").exists())

    def test_unticked_add_ons_are_untouched(self):
        self.sync("stock_out")
        self.assertFalse(self.AddOn.objects.filter(branch=self.target).exists())
