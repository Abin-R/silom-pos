"""Add-ons: backoffice pages, the till feed, and add-on lines on a sale.

Run:
    python manage.py test bravepos.tests.test_add_ons \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bravepos import add_ons
from bravepos.models import (
    AddOn, AddOnCategory, Branch, BranchSession, Order, OrderItem, Product, Staff,
    StockMovement,
)
from bravepos.receipt_image import slip_line_text

from .factories import make_branch, make_product, make_shop


class Fixture(TestCase):
    @classmethod
    def setUpTestData(cls):
        make_shop()
        # Add-ons are on at every branch (add_ons.enabled_for); ``live`` is
        # an ordinary (non-test) branch to prove it.
        cls.branch = make_branch("Silom")
        cls.other = make_branch("Samyan")
        Branch.objects.filter(pk__in=[cls.branch.pk, cls.other.pk]).update(is_test=True)
        cls.branch.refresh_from_db()
        cls.other.refresh_from_db()
        cls.live = make_branch("Siam Paragon")
        cls.cake = make_product(cls.branch, name="Chocolate Cake", price="450.00", stock=10)
        cls.cake.barcode = "CAKE-1"
        cls.cake.save()
        cls.cookie = make_product(cls.branch, name="Cookie", price="60.00", stock=10)
        cls.other_cake = make_product(cls.other, name="Chocolate Cake", price="450.00", stock=5)
        cls.other_cake.barcode = "CAKE-1"
        cls.other_cake.save()

        cls.sign = AddOn.objects.create(branch=cls.branch, name="Congrats Sign (Gold)",
                                        price=Decimal("50"), cost=Decimal("12"))
        cls.card = AddOn.objects.create(branch=cls.branch, name="Birthday Postcard",
                                        price=Decimal("30"), cost=Decimal("5"))
        cls.foreign = AddOn.objects.create(branch=cls.other, name="Candle", price=Decimal("10"))
        cls.extras = AddOnCategory.objects.create(branch=cls.branch, name="Cake extras",
                                                  max_select=2)
        cls.extras.add_ons.set([cls.sign, cls.card])
        cls.extras.products.set([cls.cake])

        cls.password = "correct-horse-battery"
        cls.admin = Staff(name="Admin", username="addonadmin", email="addon@therollingpinn.com",
                          role="admin", active=True, backoffice_access=True)
        cls.admin.set_password(cls.password)
        cls.admin.save()
        cls.admin.branches.add(cls.branch, cls.other)

        cashier = Staff.objects.create(name="Cashier", email="c@test.local",
                                       password_hash="x", role="cashier")
        cashier.branches.add(cls.branch)
        cls.token = "tok" * 12
        BranchSession.objects.create(token=cls.token, branch=cls.branch, staff=cashier)

    def setUp(self):
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.token}"}
        self.scope = f"?branch={self.branch.id}"

    def login(self):
        self.assertTrue(self.client.login(username="addonadmin", password=self.password))

    def sell(self, add_on_entries, qty=2, price=450, **extra):
        line_add_ons = sum(Decimal(str(a.get("price", 0))) * a.get("qty", 1)
                           for a in add_on_entries)
        gross = (Decimal(price) + line_add_ons) * qty
        body = {
            "items": [{"product_id": str(self.cake.id), "name": self.cake.name,
                       "price": price, "qty": qty, "add_ons": add_on_entries}],
            "subtotal": str(gross), "total": str(gross), "payment_method": "Cash",
            "paid_amount": str(gross), **extra,
        }
        res = self.client.post("/api/orders", body, content_type="application/json", **self.auth)
        self.assertEqual(res.status_code, 201, res.content)
        return res


class BackofficePageTests(Fixture):
    def test_pages_render(self):
        self.login()
        for url in [
            reverse("backoffice:add_on_list"),
            reverse("backoffice:add_on_new"),
            reverse("backoffice:add_on_detail", args=[self.sign.id]),
            reverse("backoffice:add_on_category_list"),
            reverse("backoffice:add_on_category_new"),
            reverse("backoffice:add_on_category_detail", args=[self.extras.id]),
            reverse("backoffice:product_detail", args=[self.cake.id]),
        ]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url + self.scope).status_code, 200)
        listing = self.client.get(reverse("backoffice:add_on_list") + self.scope)
        self.assertContains(listing, "Congrats Sign (Gold)")
        self.assertNotContains(listing, "Candle")
        product = self.client.get(reverse("backoffice:product_detail", args=[self.cake.id]) + self.scope)
        self.assertContains(product, "Cake extras")

    def test_another_branchs_row_is_a_404(self):
        self.login()
        url = reverse("backoffice:add_on_detail", args=[self.foreign.id]) + self.scope
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_create_and_edit_an_add_on(self):
        self.login()
        self.client.post(reverse("backoffice:add_on_new") + self.scope,
                         {"name": "Silver Sign", "price": "50", "cost": "10", "active": "on"})
        silver = AddOn.objects.get(name="Silver Sign")
        self.assertEqual((silver.branch, silver.price, silver.cost),
                         (self.branch, Decimal("50"), Decimal("10")))
        self.assertFalse(AddOn.objects.filter(branch=self.other, name="Silver Sign").exists())

        self.client.post(reverse("backoffice:add_on_detail", args=[silver.id]) + self.scope,
                         {"name": "Silver Sign", "price": "abc", "cost": "10", "active": "on"})
        silver.refresh_from_db()
        self.assertEqual(silver.price, Decimal("50"))  # bad input saved nothing

    def test_sync_to_all_branches_creates_then_follows_a_rename(self):
        self.login()
        self.client.post(reverse("backoffice:add_on_detail", args=[self.sign.id]) + self.scope,
                         {"name": "Congrats Sign (Gold)", "price": "55", "cost": "12",
                          "active": "on", "sync_all": "1"})
        copy = AddOn.objects.get(branch=self.other, name="Congrats Sign (Gold)")
        self.assertEqual(copy.price, Decimal("55"))
        self.client.post(reverse("backoffice:add_on_detail", args=[self.sign.id]) + self.scope,
                         {"name": "Gold Sign", "price": "55", "cost": "12",
                          "active": "on", "sync_all": "1"})
        copy.refresh_from_db()
        self.assertEqual(copy.name, "Gold Sign")
        self.assertEqual(AddOn.objects.filter(branch=self.other).count(), 2)  # + Candle

    def test_category_form_links_and_syncs_by_barcode(self):
        self.login()
        res = self.client.post(reverse("backoffice:add_on_category_new") + self.scope, {
            "name": "Postcards", "min_select": "1", "max_select": "1", "order": "2",
            "active": "on", "add_ons": [str(self.card.id), str(self.foreign.id)],
            "products": [str(self.cake.id), str(self.cookie.id), str(self.other_cake.id)],
            "sync_all": "1",
        })
        self.assertEqual(res.status_code, 302)
        cat = AddOnCategory.objects.get(branch=self.branch, name="Postcards")
        self.assertEqual(list(cat.add_ons.all()), [self.card])  # foreign id ignored
        self.assertEqual(set(cat.products.all()), {self.cake, self.cookie})
        there = AddOnCategory.objects.get(branch=self.other, name="Postcards")
        self.assertEqual(list(there.products.all()), [self.other_cake])  # Cookie not sold there
        self.assertEqual([a.name for a in there.add_ons.all()], ["Birthday Postcard"])
        self.assertEqual(there.add_ons.get().branch, self.other)

    def test_min_above_max_is_refused(self):
        self.login()
        self.client.post(reverse("backoffice:add_on_category_new") + self.scope, {
            "name": "Bad", "min_select": "3", "max_select": "1", "add_ons": [str(self.card.id)]})
        self.assertFalse(AddOnCategory.objects.filter(name="Bad").exists())

    def test_product_form_tab_links_and_unlinks(self):
        self.login()
        url = reverse("backoffice:product_detail", args=[self.cookie.id]) + self.scope
        page = self.client.get(url)
        form = {k: v for k, v in {
            "name": self.cookie.name, "price": "60", "cost": "0", "barcode": "COOKIE-1",
            "category": str(self.cookie.category_id), "stock": "10",
        }.items()}
        form.update({"addon_tab": "1", "addon_categories": [str(self.extras.id)]})
        self.client.post(url, form)
        self.assertIn(self.extras, self.cookie.addon_categories.all())
        form.pop("addon_categories")
        self.client.post(url, form)
        self.assertNotIn(self.extras, self.cookie.addon_categories.all())
        self.assertEqual(page.status_code, 200)

    def test_edit_from_a_product_page_returns_there(self):
        """The pencil on a product's add-on card edits that category and
        saving, cancelling or deleting goes back to the product's Add-ons tab."""
        self.login()
        product_page = self.client.get(
            reverse("backoffice:product_detail", args=[self.cake.id]) + self.scope)
        edit_url = (reverse("backoffice:add_on_category_detail", args=[self.extras.id])
                    + f"?branch={self.branch.id}&from_product={self.cake.id}")
        self.assertContains(product_page, edit_url.replace("&", "&amp;"))
        back = reverse("backoffice:product_detail", args=[self.cake.id])
        form = self.client.get(edit_url)
        self.assertContains(form, f"Back to {self.cake.name}")
        res = self.client.post(edit_url, {
            "name": "Cake extras", "min_select": "0", "max_select": "2", "order": "0",
            "active": "on", "add_ons": [str(self.sign.id)], "products": [str(self.cake.id)]})
        self.assertEqual(res.status_code, 302)
        self.assertTrue(res["Location"].startswith(back))
        self.assertTrue(res["Location"].endswith("#addon"))
        self.assertEqual(list(self.extras.add_ons.all()), [self.sign])
        # Another branch's product is not a place to go back to.
        res = self.client.post(
            reverse("backoffice:add_on_category_detail", args=[self.extras.id])
            + f"?branch={self.branch.id}&from_product={self.other_cake.id}", {
                "name": "Cake extras", "min_select": "0", "max_select": "2", "order": "0",
                "active": "on", "add_ons": [str(self.sign.id)], "products": [str(self.cake.id)]})
        self.assertTrue(res["Location"].startswith(reverse("backoffice:add_on_category_list")))

    def test_new_category_from_a_product_starts_on_it(self):
        self.login()
        url = (reverse("backoffice:add_on_category_new")
               + f"?branch={self.branch.id}&from_product={self.cookie.id}")
        page = self.client.get(url)
        self.assertEqual(page.context["picked_products"], {self.cookie.pk})

    def test_category_list_filters_by_product_and_search(self):
        self.login()
        sizes = AddOnCategory.objects.create(branch=self.branch, name="Size", min_select=1,
                                             max_select=1)
        sizes.products.set([self.cookie])
        sizes.add_ons.set([self.card])
        url = reverse("backoffice:add_on_category_list")
        everything = self.client.get(url + self.scope)
        self.assertEqual(set(everything.context["categories"]), {self.extras, sizes})
        self.assertContains(everything, "Chocolate Cake")  # rows name their products
        mine = self.client.get(url + self.scope + f"&product={self.cookie.id}")
        self.assertEqual(list(mine.context["categories"]), [sizes])
        self.assertContains(mine, "Show all categories")
        # Edits from the filtered list come back to it.
        self.assertContains(mine, f"product={self.cookie.id}")
        for q, want in [("size", [sizes]), ("chocolate", [self.extras]),
                        ("congrats", [self.extras]), ("nothing-like-it", [])]:
            with self.subTest(q=q):
                res = self.client.get(url + self.scope + f"&q={q}")
                self.assertEqual(list(res.context["categories"]), want)
        # Several matching products don't repeat the row.
        both = self.client.get(url + self.scope + "&q=c")
        self.assertEqual(len(both.context["categories"]), 2)
        res = self.client.post(
            reverse("backoffice:add_on_category_detail", args=[sizes.id])
            + self.scope + f"&product={self.cookie.id}", {
                "name": "Size", "min_select": "1", "max_select": "1", "order": "0",
                "active": "on", "add_ons": [str(self.card.id)], "products": [str(self.cookie.id)]})
        self.assertIn(f"product={self.cookie.id}", res["Location"])

    def _category_post(self, **extra):
        base = {"name": "Cake extras", "min_select": "0", "max_select": "2", "order": "0",
                "active": "on", "products": [str(self.cake.id)]}
        base.update(extra)
        return self.client.post(
            reverse("backoffice:add_on_category_detail", args=[self.extras.id]) + self.scope, base)

    def test_options_edit_in_place_add_and_remove(self):
        self.login()
        page = self.client.get(
            reverse("backoffice:add_on_category_detail", args=[self.extras.id]) + self.scope)
        self.assertContains(page, f'name="opt_price_{self.sign.id}"')
        self.assertNotContains(page, f'name="opt_price_{self.foreign.id}"')
        res = self._category_post(**{
            # Sign kept and edited; Postcard removed (not posted); a new 3lb.
            "add_ons": [str(self.sign.id)],
            f"opt_name_{self.sign.id}": "Congrats Sign (Gold)",
            f"opt_name_th_{self.sign.id}": "ป้าย",
            f"opt_price_{self.sign.id}": "65.50",
            f"opt_active_{self.sign.id}": "on",
            "new_name": ["3lb", ""], "new_name_th": ["", ""], "new_price": ["1200", ""],
        })
        self.assertEqual(res.status_code, 302)
        self.sign.refresh_from_db()
        self.assertEqual((self.sign.price, self.sign.name_th), (Decimal("65.50"), "ป้าย"))
        three = AddOn.objects.get(branch=self.branch, name="3lb")
        self.assertEqual((three.price, three.active), (Decimal("1200"), True))
        self.assertEqual(set(self.extras.add_ons.all()), {self.sign, three})
        self.assertTrue(AddOn.objects.filter(pk=self.card.pk).exists())  # removed ≠ deleted

    def test_option_switched_off_and_bad_price_refused(self):
        self.login()
        self._category_post(**{
            "add_ons": [str(self.sign.id), str(self.card.id)],
            f"opt_name_{self.sign.id}": "Congrats Sign (Gold)", f"opt_price_{self.sign.id}": "50",
            f"opt_name_{self.card.id}": "Birthday Postcard", f"opt_price_{self.card.id}": "30",
        })
        self.sign.refresh_from_db()
        self.assertFalse(self.sign.active)  # box unticked
        res = self._category_post(**{
            "add_ons": [str(self.sign.id)],
            f"opt_name_{self.sign.id}": "Renamed", f"opt_price_{self.sign.id}": "abc",
            "new_name": ["5lb"], "new_price": ["-1"],
        })
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'value="Renamed"')  # comes back as typed
        self.assertContains(res, 'value="5lb"')
        self.sign.refresh_from_db()
        self.assertEqual(self.sign.name, "Congrats Sign (Gold)")
        self.assertFalse(AddOn.objects.filter(name="5lb").exists())
        self.assertEqual(set(self.extras.add_ons.all()), {self.sign, self.card})

    def test_option_shared_with_another_category_says_so(self):
        self.login()
        other = AddOnCategory.objects.create(branch=self.branch, name="Size")
        other.add_ons.set([self.sign])
        other.products.set([self.cookie])
        page = self.client.get(
            reverse("backoffice:add_on_category_detail", args=[self.extras.id]) + self.scope)
        self.assertContains(page, "Also in 1 other category")
        self.assertContains(page, "Size · Cookie")
        # The picker offers what is not already here, labelled by category.
        self.assertEqual([x["a"] for x in page.context["picker_add_ons"]], [])
        AddOn.objects.create(branch=self.branch, name="1lb", price=Decimal("0"))
        page = self.client.get(
            reverse("backoffice:add_on_category_detail", args=[self.extras.id]) + self.scope)
        self.assertEqual([x["a"].name for x in page.context["picker_add_ons"]], ["1lb"])

    def test_option_ids_from_another_branch_are_ignored(self):
        self.login()
        self._category_post(**{
            "add_ons": [str(self.sign.id), str(self.foreign.id)],
            f"opt_name_{self.foreign.id}": "Hacked", f"opt_price_{self.foreign.id}": "1",
        })
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.name, "Candle")
        self.assertEqual(list(self.extras.add_ons.all()), [self.sign])

    def test_delete_a_sold_add_on_switches_it_off(self):
        self.login()
        self.sell([{"add_on_id": str(self.card.id), "name": self.card.name, "price": 30, "qty": 1}])
        self.client.post(reverse("backoffice:add_on_delete", args=[self.card.id]) + self.scope)
        self.card.refresh_from_db()
        self.assertFalse(self.card.active)
        spare = AddOn.objects.create(branch=self.branch, name="Spare", price=1)
        self.client.post(reverse("backoffice:add_on_delete", args=[spare.id]) + self.scope)
        self.assertFalse(AddOn.objects.filter(pk=spare.pk).exists())


class AllBranchesTests(Fixture):
    """Add-ons are live at every branch, not only test branches."""

    def setUp(self):
        super().setUp()
        self.live_cake = make_product(self.live, name="Chocolate Cake", price="450.00", stock=5)
        self.live_cake.barcode = "CAKE-1"
        self.live_cake.save()
        self.live_cat = AddOnCategory.objects.create(branch=self.live, name="Old extras")
        self.live_cat.add_ons.set([AddOn.objects.create(branch=self.live, name="Sign", price=50)])
        self.live_cat.products.set([self.live_cake])

    def test_a_live_branchs_till_gets_its_feed(self):
        self.assertFalse(self.live.is_test)
        self.assertTrue(add_ons.enabled_for(self.live))
        self.assertFalse(add_ons.enabled_for(None))
        cashier = Staff.objects.create(name="Live cashier", email="lc@test.local",
                                       password_hash="x", role="cashier")
        cashier.branches.add(self.live)
        BranchSession.objects.create(token="liv" * 12, branch=self.live, staff=cashier)
        res = self.client.get("/api/add-on-categories", HTTP_AUTHORIZATION="Bearer " + "liv" * 12)
        feed = res.json()["add_on_categories"]
        self.assertEqual([c["name"] for c in feed], ["Old extras"])
        self.assertEqual(feed[0]["product_ids"], [str(self.live_cake.id)])

    def test_backoffice_pages_at_a_live_branch(self):
        self.login()
        scope = f"?branch={self.live.id}"
        listing = self.client.get(reverse("backoffice:add_on_list") + scope)
        self.assertNotContains(listing, "test branches only")
        self.assertContains(listing, reverse("backoffice:add_on_new"))
        cats = self.client.get(reverse("backoffice:add_on_category_list") + scope)
        self.assertContains(cats, "Old extras")
        for url in (reverse("backoffice:add_on_new"), reverse("backoffice:add_on_category_new"),
                    reverse("backoffice:add_on_category_detail", args=[self.live_cat.id])):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url + scope).status_code, 200)
        product = self.client.get(reverse("backoffice:product_detail", args=[self.live_cake.id]) + scope)
        self.assertNotContains(product, "test branches only")
        self.assertContains(product, 'name="addon_tab"')

    def test_product_save_at_a_live_branch_saves_links(self):
        add_ons.save_product_tab(self.live_cake, _QueryDict("addon_tab=1"))
        self.assertEqual(list(self.live_cake.addon_categories.all()), [])

    def test_sync_to_all_branches_reaches_live_branches(self):
        targets = add_ons.sync_targets(self.branch)
        self.assertIn(self.other, targets)
        self.assertIn(self.live, targets)
        add_ons.fanout_add_on_category(self.extras)
        self.assertTrue(AddOnCategory.objects.filter(branch=self.other, name="Cake extras").exists())
        self.assertTrue(AddOnCategory.objects.filter(branch=self.live, name="Cake extras").exists())
        self.assertTrue(AddOn.objects.filter(branch=self.live, name="Birthday Postcard").exists())


def _QueryDict(q):
    from django.http import QueryDict
    return QueryDict(q)


class FeedTests(Fixture):
    def test_feed_shape_and_scope(self):
        res = self.client.get("/api/add-on-categories", **self.auth)
        self.assertEqual(res.status_code, 200)
        feed = res.json()["add_on_categories"]
        self.assertEqual(len(feed), 1)
        cat = feed[0]
        self.assertEqual(cat["name"], "Cake extras")
        self.assertEqual((cat["min_select"], cat["max_select"]), (0, 2))
        self.assertEqual(cat["product_ids"], [str(self.cake.id)])
        self.assertEqual(sorted(a["name"] for a in cat["add_ons"]),
                         ["Birthday Postcard", "Congrats Sign (Gold)"])

    def test_inactive_add_ons_and_empty_categories_are_left_out(self):
        self.card.active = False
        self.card.save()
        AddOnCategory.objects.create(branch=self.branch, name="Empty")
        feed = add_ons.till_feed(self.branch)
        self.assertEqual([c["name"] for c in feed], ["Cake extras"])
        self.assertEqual([a["name"] for a in feed[0]["add_ons"]], ["Congrats Sign (Gold)"])

    def test_needs_a_session(self):
        self.assertIn(self.client.get("/api/add-on-categories").status_code, (401, 403))


class SaleTests(Fixture):
    def test_add_ons_become_child_lines_without_stock(self):
        res = self.sell([
            {"add_on_id": str(self.sign.id), "name": self.sign.name, "price": 50, "qty": 1},
            {"add_on_id": str(self.card.id), "name": self.card.name, "price": 30, "qty": 2},
        ], qty=2)
        order = Order.objects.get(pk=res.json()["id"])
        parent = order.items.get(parent__isnull=True)
        children = {c.name: c for c in parent.add_on_lines.all()}
        self.assertEqual(children["Congrats Sign (Gold)"].qty, 2)
        self.assertEqual(children["Birthday Postcard"].qty, 4)
        self.assertEqual(children["Birthday Postcard"].cost, Decimal("5"))
        self.assertIsNone(children["Birthday Postcard"].product_id)
        lines = sum(it.price * it.qty for it in order.items.all())
        self.assertEqual(lines, order.subtotal)  # 900 + 100 + 120
        self.assertEqual(order.subtotal, Decimal("1120"))
        self.cake.refresh_from_db()
        self.assertEqual(self.cake.stock, 8)
        self.assertEqual(StockMovement.objects.filter(document_no=order.order_number).count(), 1)

        items = res.json()["items"]
        self.assertEqual(items[0]["parent_id"], None)
        self.assertEqual({i["parent_id"] for i in items[1:]}, {items[0]["id"]})

    def test_unknown_add_on_is_kept_as_sent(self):
        res = self.sell([{"add_on_id": str(self.foreign.id), "name": "Candle", "price": 10, "qty": 1}],
                        qty=1)
        child = OrderItem.objects.get(order_id=res.json()["id"], parent__isnull=False)
        self.assertIsNone(child.add_on)
        self.assertEqual((child.name, child.price), ("Candle", Decimal("10")))

    def test_old_till_without_add_ons_unchanged(self):
        self.sell([], qty=1)
        self.assertFalse(OrderItem.objects.filter(parent__isnull=False).exists())

    def test_void_returns_only_product_stock(self):
        res = self.sell([{"add_on_id": str(self.sign.id), "name": self.sign.name,
                          "price": 50, "qty": 1}], qty=1)
        out = self.client.put(f"/api/orders/{res.json()['id']}/status",
                               {"status": "cancel", "cancel_type": "void"},
                               content_type="application/json", **self.auth)
        self.assertEqual(out.status_code, 200, out.content)
        self.cake.refresh_from_db()
        self.assertEqual(self.cake.stock, 10)


class ReportTests(Fixture):
    def setUp(self):
        super().setUp()
        self.order_id = self.sell([
            {"add_on_id": str(self.sign.id), "name": self.sign.name, "price": 50, "qty": 1},
        ], qty=2).json()["id"]
        self.login()

    def test_transaction_row_add_on_total(self):
        from backoffice.views import _build_transaction_row
        order = Order.objects.get(pk=self.order_id)
        row = _build_transaction_row(order, Decimal(7), "inclusive", Decimal(0))
        self.assertEqual(row["add_on_total"], Decimal("100"))
        self.assertEqual(row["line_count"], 1)
        self.assertEqual([d["add_on"] for d in row["items"]], [False, True])

    def test_sell_report_folds_add_ons_into_the_line(self):
        from backoffice.views import _report_sell_items, _sell_row
        from datetime import date
        rows = [_sell_row(it) for it in _report_sell_items(self.branch, date.today(), date.today())]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["add_on_total"], Decimal("100"))
        self.assertEqual(rows[0]["total"], Decimal("1000"))
        page = self.client.get(reverse("backoffice:report_sell") + self.scope)
        self.assertContains(page, "+ Congrats Sign (Gold)")

    def test_sku_report_and_profit(self):
        from backoffice.views import _report_sku_rows, _profit_expr
        from datetime import date
        rows = _report_sku_rows(self.branch, date.today(), date.today())
        self.assertEqual([r["name"] for r in rows], ["Chocolate Cake"])
        child = OrderItem.objects.filter(order_id=self.order_id, parent__isnull=False)
        profit = child.annotate(p=_profit_expr()).get().p
        self.assertEqual(profit, Decimal("76"))  # (50 - 12) × 2

    def test_sales_by_add_on_report(self):
        from backoffice.addon_views import _report_add_on_rows
        from datetime import date
        # A second bill: the sign once more, plus a postcard; and a plain cookie bill.
        self.sell([
            {"add_on_id": str(self.sign.id), "name": self.sign.name, "price": 50, "qty": 1},
            {"add_on_id": str(self.card.id), "name": self.card.name, "price": 30, "qty": 2},
        ], qty=1)
        rows = _report_add_on_rows(self.branch, date.today(), date.today())
        self.assertEqual([r["name"] for r in rows], ["Congrats Sign (Gold)", "Birthday Postcard"])
        sign, card = rows
        self.assertEqual((sign["quantity"], sign["bills"], sign["sales"]), (3, 2, Decimal("150")))
        self.assertEqual((sign["cost"], sign["profit"]), (Decimal("36"), Decimal("114")))
        self.assertEqual((card["quantity"], card["sales"]), (2, Decimal("60")))
        self.assertEqual(sign["sold_on"], ["Chocolate Cake"])
        self.assertEqual(sign["categories"], "Cake extras")
        # Another branch's report sees none of it.
        self.assertEqual(_report_add_on_rows(self.other, date.today(), date.today()), [])

        page = self.client.get(reverse("backoffice:report_add_on") + self.scope)
        self.assertContains(page, "Birthday Postcard")
        self.assertContains(page, "2 of 2 bills")
        csv = self.client.get(reverse("backoffice:report_add_on_export") + self.scope)
        self.assertEqual(csv.status_code, 200)
        self.assertIn("Congrats Sign (Gold)", csv.content.decode())

    def test_sales_by_add_on_keeps_a_deleted_add_on(self):
        from backoffice.addon_views import _report_add_on_rows
        from datetime import date
        self.sign.delete()
        rows = _report_add_on_rows(self.branch, date.today(), date.today())
        self.assertEqual(rows[0]["name"], "Congrats Sign (Gold)")
        self.assertTrue(rows[0]["deleted"])
        self.assertEqual(rows[0]["sales"], Decimal("100"))

    def test_slips(self):
        self.assertEqual(slip_line_text({"name": "Sign", "qty": 2, "add_on": True}), "      + 2x Sign")
        self.assertEqual(slip_line_text({"name": "Cake", "qty": 2}), "2    Cake")
        order = Order.objects.get(pk=self.order_id)
        from bravepos.receipt_image import render_customer_slip
        self.assertTrue(render_customer_slip(order).startswith(b"\x89PNG"))
        page = self.client.get(reverse("backoffice:receipt_print", args=[order.order_number]))
        self.assertContains(page, "+ 2x Congrats Sign (Gold)")
        trx = self.client.get(reverse("backoffice:transactions") + self.scope + f"&o={order.id}")
        self.assertContains(trx, "+ Congrats Sign (Gold)")
