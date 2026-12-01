"""Backoffice Periodic stock check.

Run:
    python manage.py test bravepos.tests.test_backoffice_periodic_check \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from backoffice.periodic_check_views import PERIODIC_CHECK_TYPE
from bravepos.models import StockDocument, StockMovement
from bravepos.tests.test_user_management_and_audit import make_user, sign_in

from .factories import make_branch, make_product


class PeriodicCheckTests(TestCase):
    def setUp(self):
        self.branch = make_branch(name="Central Ayutthaya")
        self.mousse = make_product(self.branch, name="Raspberry Mousse", stock=4)
        self.mousse.cost = Decimal("40")
        self.mousse.save()
        self.pop = make_product(self.branch, name="Choco Gems Pop", stock=10)
        self.tart = make_product(self.branch, name="Egg Tart", stock=6)
        self.url = reverse("backoffice:periodic_check") + f"?branch={self.branch.id}"
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))

    def _post(self, lines):
        return self.client.post(self.url, {
            "product_id": [str(p.id) for p, _s, _c in lines],
            "seen": [str(s) for _p, s, _c in lines],
            "count": [str(c) for _p, _s, c in lines],
        })

    def _stock(self):
        for p in (self.mousse, self.pop, self.tart):
            p.refresh_from_db()
        return self.mousse.stock, self.pop.stock, self.tart.stock

    def test_page_lists_every_active_product_with_on_hand(self):
        gone = make_product(self.branch, name="Retired Cake", stock=3)
        gone.active = False
        gone.save()
        page = self.client.get(self.url)
        self.assertContains(page, "Raspberry Mousse")
        self.assertContains(page, "Egg Tart")
        self.assertContains(page, f'data-pid="{self.pop.id}" data-stock="10"')
        self.assertNotContains(page, "Retired Cake")

    def test_category_filter_offers_the_branch_categories(self):
        from bravepos.models import Category
        cakes = Category.objects.create(branch=self.branch, name="Cakes", color="#fff", order=2)
        self.mousse.category = cakes
        self.mousse.save()
        self.tart.category = None
        self.tart.save()
        page = self.client.get(self.url)
        self.assertContains(page, f'<option value="{cakes.id}">Cakes</option>')
        self.assertContains(page, f'<option value="{self.pop.category_id}">Drinks</option>')
        self.assertContains(page, '<option value="none">No category</option>')
        self.assertContains(page, f'data-pid="{self.mousse.id}" data-stock="4"\n            data-cat="{cakes.id}"')

    def test_ups_go_on_a_stock_in_and_downs_on_a_stock_out(self):
        # Mousse: 4 on hand, 5 in shop → +1.  Pop: 10 → 7, −3.  Tart matches.
        res = self._post([(self.mousse, 4, 5), (self.pop, 10, 7), (self.tart, 6, 6)])
        self.assertRedirects(res, self.url, fetch_redirect_response=False)
        self.assertEqual(self._stock(), (5, 7, 6))

        doc_in = StockDocument.objects.get(type="in")
        doc_out = StockDocument.objects.get(type="out")
        self.assertEqual((doc_in.reason, doc_out.reason), (PERIODIC_CHECK_TYPE, PERIODIC_CHECK_TYPE))
        self.assertEqual([(it.product, it.qty, it.price) for it in doc_in.items.all()],
                         [(self.mousse, Decimal(1), Decimal("40"))])
        self.assertEqual([(it.product, it.qty) for it in doc_out.items.all()], [(self.pop, Decimal(3))])
        self.assertEqual(
            sorted(StockMovement.objects.values_list("product_name", "type", "qty")),
            [("Choco Gems Pop", "out", 3), ("Raspberry Mousse", "in", 1)])

        # The next visit reports what was filed, once, and clears the draft.
        page = self.client.get(self.url)
        self.assertContains(page, doc_in.document_no)
        self.assertContains(page, doc_out.document_no)
        self.assertContains(page, "the draft has been filed")
        again = self.client.get(self.url)
        self.assertNotContains(again, doc_in.document_no)
        self.assertNotContains(again, "the draft has been filed")

    def test_only_increases_files_no_stock_out(self):
        self._post([(self.mousse, 4, 9)])
        self.assertEqual(list(StockDocument.objects.values_list("type", flat=True)), ["in"])
        self.assertEqual(self._stock(), (9, 10, 6))

    def test_all_matching_files_nothing(self):
        res = self._post([(self.mousse, 4, 4), (self.tart, 6, 6)])
        self.assertRedirects(res, self.url, fetch_redirect_response=False)
        self.assertFalse(StockDocument.objects.exists())
        self.assertContains(self.client.get(self.url), "no stock changed")

    def test_stock_moved_since_the_page_opened_saves_nothing(self):
        # A sale took the mousse from 4 to 3 while the shop was being counted.
        self.mousse.stock = 3
        self.mousse.save()
        res = self._post([(self.mousse, 4, 5), (self.pop, 10, 7)])
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, "On hand changed for Raspberry Mousse")
        self.assertContains(res, f'data-pid="{self.mousse.id}" data-stock="3"')
        self.assertFalse(StockDocument.objects.exists())
        self.assertEqual(self._stock(), (3, 10, 6))

    def test_double_submit_files_once(self):
        lines = [(self.mousse, 4, 5), (self.pop, 10, 7)]
        self._post(lines)
        res = self._post(lines)
        self.assertRedirects(res, self.url, fetch_redirect_response=False)
        self.assertEqual(StockDocument.objects.count(), 2)
        self.assertEqual(self._stock(), (5, 7, 6))

    def test_bad_counts_are_refused(self):
        for count, msg in [("-1", "whole number"), ("1.5", "whole number"), ("x", "whole number")]:
            with self.subTest(count=count):
                self.assertContains(self._post([(self.mousse, 4, count)]), msg)
        self.assertContains(self._post([]), "Type a count for at least one product.")
        self.assertFalse(StockDocument.objects.exists())

    def test_other_branch_products_are_ignored(self):
        other = make_branch(name="Khlong San")
        theirs = make_product(other, name="Their Cake", stock=2)
        self.assertContains(self._post([(theirs, 2, 9)]), "Type a count for at least one product.")
        theirs.refresh_from_db()
        self.assertEqual(theirs.stock, 2)

    def test_packer_cannot_open_it(self):
        self.client = self.client_class()
        sign_in(self.client, make_user(username="pk", email="pk@example.com", role="packer"))
        self.assertNotEqual(self.client.get(self.url).status_code, 200)
        self._post([(self.mousse, 4, 9)])
        self.assertFalse(StockDocument.objects.exists())


class PeriodicCheckAlertTests(TestCase):
    """A count is not stock received or sent twice: it stays out of the
    repeat-stock alert, and nothing else can file under its type."""

    def setUp(self):
        self.branch = make_branch(name="Central Ayutthaya")
        self.mousse = make_product(self.branch, name="Raspberry Mousse", stock=4)
        self.pop = make_product(self.branch, name="Choco Gems Pop", stock=10)
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))

    def test_periodic_check_documents_are_not_counted_for_the_alert(self):
        from bravepos.models import StockDocumentAlertEvent
        from bravepos.views import save_stock_in_document
        url = reverse("backoffice:periodic_check") + f"?branch={self.branch.id}"
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(url, {"product_id": [str(self.mousse.id), str(self.pop.id)],
                                   "seen": ["4", "10"], "count": ["6", "8"]})
        self.assertEqual(StockDocument.objects.count(), 2)
        self.assertFalse(StockDocumentAlertEvent.objects.exists())

        # A real stock in afterwards is the day's first, not its third.
        with self.captureOnCommitCallbacks(execute=True):
            save_stock_in_document(self.branch, [(self.mousse, Decimal(1), Decimal(0), Decimal(0))],
                                   reason="Shop Supply")
        from bravepos.models import StockDocumentAlertDay
        day = StockDocumentAlertDay.objects.get(document_type="in")
        self.assertEqual((day.document_count, day.triggered_at), (1, None))

    def test_type_name_is_reserved(self):
        from bravepos.models import StockInReason, is_reserved_stock_type
        for name in ("Periodic stock check", "  periodic STOCK check "):
            self.assertTrue(is_reserved_stock_type(name), name)
        res = self.client.post(reverse("backoffice:stock_in_types") + f"?branch={self.branch.id}",
                               {"name": "Periodic stock check"})
        self.assertContains(res, "is reserved")
        self.assertFalse(StockInReason.objects.filter(name__iexact="Periodic stock check").exists())


class PeriodicCheckHistoryTests(TestCase):
    """Inventory reports → Periodic stock check: the saved counts."""

    def setUp(self):
        self.branch = make_branch(name="Central Ayutthaya")
        self.mousse = make_product(self.branch, name="Raspberry Mousse", stock=4)
        self.pop = make_product(self.branch, name="Choco Gems Pop", stock=10)
        self.count_url = reverse("backoffice:periodic_check") + f"?branch={self.branch.id}"
        self.url = reverse("backoffice:periodic_checks") + f"?branch={self.branch.id}"
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))

    def _count(self, lines):
        return self.client.post(self.count_url, {
            "product_id": [str(p.id) for p, _s, _c in lines],
            "seen": [str(s) for _p, s, _c in lines],
            "count": [str(c) for _p, _s, c in lines],
        })

    def test_lists_each_check_with_its_stock_in_and_stock_out(self):
        self._count([(self.mousse, 4, 6), (self.pop, 10, 7)])     # +2 / −3
        doc_in = StockDocument.objects.get(type="in")
        doc_out = StockDocument.objects.get(type="out")
        page = self.client.get(self.url)
        self.assertContains(page, "1 check ")
        self.assertContains(page, reverse("backoffice:stock_in_document", args=[doc_in.id]))
        self.assertContains(page, reverse("backoffice:stock_out_document", args=[doc_out.id]))
        self.assertContains(page, doc_in.document_no)
        self.assertContains(page, "1 product, +2")
        self.assertContains(page, "1 product, −3")
        self.assertContains(page, "Count stock")

    def test_a_count_that_matched_says_no_stock_changed(self):
        self._count([(self.mousse, 4, 4)])
        self.assertContains(self.client.get(self.url), "Every count matched on hand")

    def test_only_the_branch_in_the_header(self):
        other = make_branch(name="Siam Paragon")
        tart = make_product(other, name="Egg Tart", stock=1)
        self.client.post(reverse("backoffice:periodic_check") + f"?branch={other.id}", {
            "product_id": [str(tart.id)], "seen": ["1"], "count": ["3"]})
        page = self.client.get(self.url)
        self.assertContains(page, "No periodic stock checks between")

    def test_menu_link_under_inventory_reports(self):
        page = self.client.get(self.url)
        self.assertContains(page, f'href="{reverse("backoffice:periodic_checks")}"')

    def test_viewer_can_read_it_but_gets_no_count_button(self):
        self._count([(self.mousse, 4, 6)])
        client = self.client_class()
        sign_in(client, make_user(username="view", email="view@example.com", role="viewer"))
        page = client.get(self.url)
        self.assertEqual(page.status_code, 200)
        self.assertNotContains(page, "Count stock")

    def test_packer_cannot_open_it(self):
        client = self.client_class()
        sign_in(client, make_user(username="pk", email="pk@example.com", role="packer"))
        self.assertNotEqual(client.get(self.url).status_code, 200)
