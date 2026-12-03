"""A product's name is what matches it across branches (2026-12-03).

* One product per name per branch, Removed rows included, enforced by the
  database (``product_name_unique_per_branch``) and checked by every writer.
* Adding a product in the backoffice creates it at every other branch: on
  sale when the pop-up's tick is ticked, under Removed when not.  A removed
  copy is restored by a ticked add; one already on sale keeps its own price.
* Renaming one renames every branch's copy, on sale or Removed, at open and
  closed branches — and is refused whole if a branch has a different product
  under the new name.
* A test branch's products stay at the test branches.
* The till reads products and marks favourites; adding and editing them is
  the backoffice's alone.

Run:
    python manage.py test bravepos.tests.test_product_name_identity \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from decimal import Decimal

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.urls import reverse

from bravepos import catalog
from bravepos.models import (
    Branch, BranchSession, Category, Product, Settings, Staff,
)

NAME = "Cherry Mousse Pop"


class NameTestCase(TestCase):
    """A signed-in admin; Ari (where the work happens), Silom, a closed
    branch, and a test branch."""

    @classmethod
    def setUpTestData(cls):
        cls.password = "correct-horse-battery"
        admin = Staff(
            name="Name Admin", username="nameadmin",
            email="nameadmin@therollingpinn.com", role="admin",
            active=True, backoffice_access=True,
        )
        admin.set_password(cls.password)
        admin.save()
        Settings.objects.get_or_create(id="shop")
        # The seeded EmQuartier: made a test branch so it stays out of the
        # real-branch counts below (a real branch's product reaches test
        # branches too, so it is asserted on where that matters).
        Branch.objects.update(active=False, is_test=True)
        cls.seeded = list(Branch.objects.all())
        cls.ari = Branch.objects.create(name="Ari", code="ARI")
        cls.silom = Branch.objects.create(name="Silom", code="SIL")
        cls.closed = Branch.objects.create(name="Closed Shop", code="CLS", active=False)
        cls.test = Branch.objects.create(name="Test Branch", code="TST", is_test=True)

    def setUp(self):
        self.assertTrue(
            self.client.login(username="nameadmin", password=self.password))

    def at(self, branch, name=NAME):
        return Product.objects.filter(branch=branch, name__iexact=name).first()

    def make(self, branch, name=NAME, barcode="39000", price=Decimal("120.00"), **kw):
        return Product.objects.create(branch=branch, name=name, barcode=barcode,
                                      price=price, **kw)

    def add(self, branch=None, *, on_sale=True, follow=False, **overrides):
        data = {"name": NAME, "price": "120.00", "barcode": "39000"}
        data.update(overrides)
        if on_sale:
            data["on_sale_everywhere"] = "1"
        return self.client.post(
            f"{reverse('backoffice:product_new')}?branch={(branch or self.ari).id}",
            data, follow=follow)

    def edit(self, product, follow=False, **overrides):
        data = {"name": product.name, "price": str(product.price),
                "barcode": product.barcode}
        data.update(overrides)
        return self.client.post(
            reverse("backoffice:product_detail", args=[product.id]),
            data, follow=follow)


# ── Names ────────────────────────────────────────────────────────────────────
class NormalizeTests(TestCase):

    def test_spaces_are_collapsed_and_trimmed(self):
        self.assertEqual(catalog.normalize_name("  Cherry   Mousse\tPop "), NAME)

    def test_invisible_characters_are_dropped(self):
        self.assertEqual(catalog.normalize_name("Cherry​ Mousse﻿ Pop"), NAME)

    def test_thai_is_put_in_one_form(self):
        # NFD vs NFC of the same text.
        import unicodedata
        thai = "ข้าวเหนียวมะม่วง"
        self.assertEqual(
            catalog.normalize_name(unicodedata.normalize("NFD", thai)),
            unicodedata.normalize("NFC", thai))

    def test_saving_a_product_stores_the_clean_name(self):
        branch = Branch.objects.create(name="N", code="N")
        p = Product.objects.create(branch=branch, name="  Cherry  Mousse Pop ")
        self.assertEqual(Product.objects.get(pk=p.pk).name, NAME)


class DatabaseRuleTests(NameTestCase):

    def test_a_second_row_with_the_name_is_refused(self):
        self.make(self.ari)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(self.ari, name="cherry mousse POP", barcode="1")

    def test_a_removed_row_holds_its_name(self):
        self.make(self.ari, active=False)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self.make(self.ari, barcode="1")

    def test_another_branch_may_use_it(self):
        self.make(self.ari)
        self.make(self.silom)
        self.assertEqual(Product.objects.filter(name=NAME).count(), 2)

    def test_name_taken_finds_a_removed_holder(self):
        held = self.make(self.ari, active=False)
        self.assertEqual(catalog.name_taken(self.ari, " cherry mousse pop"), held)
        self.assertIsNone(catalog.name_taken(self.ari, NAME, exclude_pk=held.pk))


class WhichBranchesTests(NameTestCase):

    def test_a_real_branch_reaches_every_other_branch_open_or_closed(self):
        names = {b.name for b in catalog.product_branches(self.ari)}
        self.assertEqual(
            names, {"Silom", "Closed Shop", "Test Branch", *(b.name for b in self.seeded)})

    def test_a_test_branch_reaches_only_test_branches(self):
        names = {b.name for b in catalog.product_branches(self.test)}
        self.assertEqual(names, {b.name for b in self.seeded})


# ── Adding ───────────────────────────────────────────────────────────────────
class AddEverywhereTests(NameTestCase):

    def test_ticked_it_goes_on_sale_everywhere_closed_branches_too(self):
        self.add()
        for branch in (self.silom, self.closed, self.test):
            copy = self.at(branch)
            self.assertIsNotNone(copy, branch.name)
            self.assertTrue(copy.active, branch.name)
            self.assertEqual(copy.barcode, "39000")
            self.assertEqual(copy.stock, 0)

    def test_unticked_the_copies_are_under_removed(self):
        self.add(on_sale=False)
        self.assertTrue(self.at(self.ari).active)
        for branch in (self.silom, self.closed):
            self.assertFalse(self.at(branch).active, branch.name)
            self.assertFalse(self.at(branch).removed_by_schedule)

    def test_ticked_a_removed_copy_is_restored(self):
        theirs = self.make(self.silom, active=False, price=Decimal("99.00"))
        self.add()
        theirs.refresh_from_db()
        self.assertTrue(theirs.active)
        self.assertEqual(theirs.price, Decimal("99.00"))
        self.assertEqual(Product.objects.filter(branch=self.silom).count(), 1)

    def test_unticked_a_removed_copy_stays_removed(self):
        theirs = self.make(self.silom, active=False)
        self.add(on_sale=False)
        theirs.refresh_from_db()
        self.assertFalse(theirs.active)

    def test_a_copy_already_on_sale_keeps_its_own_price(self):
        theirs = self.make(self.silom, price=Decimal("99.00"), stock=7)
        self.add(price="150.00")
        theirs.refresh_from_db()
        self.assertEqual((theirs.price, theirs.stock), (Decimal("99.00"), 7))

    def test_a_copy_in_another_case_takes_this_spelling(self):
        theirs = self.make(self.silom, name="cherry mousse pop")
        self.add()
        theirs.refresh_from_db()
        self.assertEqual(theirs.name, NAME)

    def test_an_id_on_sale_there_under_another_name_leaves_the_copy_removed(self):
        self.make(self.silom, name="Something else", barcode="39000")
        response = self.add(follow=True)
        copy = self.at(self.silom)
        self.assertIsNotNone(copy)
        self.assertFalse(copy.active)
        self.assertContains(response, "Left under Removed at 1 branch (Silom)")

    def test_a_removed_copy_does_not_make_an_empty_category_there(self):
        cat = Category.objects.create(branch=self.ari, name="Pops")
        self.add(on_sale=False, category=str(cat.id))
        self.assertIsNone(self.at(self.silom).category)
        self.assertFalse(Category.objects.filter(branch=self.silom).exists())

    def test_a_removed_copy_uses_a_category_the_branch_already_has(self):
        cat = Category.objects.create(branch=self.ari, name="Pops")
        theirs = Category.objects.create(branch=self.silom, name="Pops")
        self.add(on_sale=False, category=str(cat.id))
        self.assertEqual(self.at(self.silom).category, theirs)

    def test_restoring_at_every_branch_brings_the_category(self):
        cat = Category.objects.create(branch=self.ari, name="Pops")
        self.add(on_sale=False, category=str(cat.id))
        mine = self.at(self.ari)
        Product.objects.filter(pk=mine.pk).update(active=False)
        self.client.post(reverse("backoffice:product_restore", args=[mine.id]),
                         {"sync_all": "1"})
        copy = self.at(self.silom)
        self.assertTrue(copy.active)
        self.assertEqual(copy.category.name, "Pops")
        self.assertEqual(copy.category.branch, self.silom)

    def test_a_test_branch_product_stays_at_test_branches(self):
        self.add(self.test)
        self.assertIsNotNone(self.at(self.test))
        for branch in (self.ari, self.silom, self.closed):
            self.assertIsNone(self.at(branch), branch.name)
        for branch in self.seeded:
            self.assertIsNotNone(self.at(branch), branch.name)

    def test_without_the_pop_up_the_copies_wait_under_removed(self):
        # No script, no tick: the cautious answer.
        self.add(on_sale=False)
        self.assertFalse(self.at(self.silom).active)

    def test_the_banner_counts_the_branches(self):
        response = self.add(follow=True)
        self.assertContains(response, "Also on sale at 4 branches")


class PickBranchesTests(NameTestCase):
    """The pop-up's list: ticked branches sell it, the rest hold it in Removed."""

    def pick(self, *branches, **overrides):
        return self.add(on_sale=False, on_sale_picked="1",
                        on_sale_branch=[str(b.id) for b in branches], **overrides)

    def test_only_the_ticked_branches_sell_it(self):
        self.pick(self.silom)
        self.assertTrue(self.at(self.silom).active)
        self.assertFalse(self.at(self.closed).active)
        self.assertFalse(self.at(self.test).active)
        self.assertTrue(self.at(self.ari).active)  # this branch always sells it

    def test_none_ticked_puts_every_copy_under_removed(self):
        self.pick()
        for branch in (self.silom, self.closed, self.test):
            self.assertFalse(self.at(branch).active, branch.name)

    def test_a_ticked_branch_with_a_removed_copy_gets_it_back(self):
        theirs = self.make(self.silom, active=False)
        other = self.make(self.closed, active=False)
        self.pick(self.silom)
        theirs.refresh_from_db()
        other.refresh_from_db()
        self.assertTrue(theirs.active)
        self.assertFalse(other.active)

    def test_the_list_names_each_branch_and_flags_closed_and_test(self):
        response = self.client.get(
            f"{reverse('backoffice:product_new')}?branch={self.ari.id}")
        for b in (self.silom, self.closed, self.test):
            self.assertContains(response, f'value="{b.id}"')
        self.assertContains(response, ">closed</span>")
        self.assertContains(response, ">test</span>")
        self.assertContains(response, 'placeholder="Search branches…"')

    def test_the_banner_splits_on_sale_and_removed(self):
        response = self.pick(self.silom, follow=True)
        self.assertContains(response, "on sale at 1 branch (Silom)")
        self.assertContains(response, "under Removed at 3 branches")


class QuickAddTests(NameTestCase):

    def post(self, on_sale=True, **rows):
        data = {"name": ["One", "Two"], "barcode": ["Q1", "Q2"],
                "price": ["1", "1"], "category": ["", ""], "unit": ["", ""]}
        data.update(rows)
        if on_sale:
            data["on_sale_everywhere"] = "1"
        return self.client.post(
            f"{reverse('backoffice:product_bulk_add')}?branch={self.ari.id}", data,
            follow=True)

    def test_each_row_reaches_every_branch(self):
        self.post()
        for name in ("One", "Two"):
            self.assertTrue(self.at(self.silom, name).active)

    def test_unticked_they_wait_under_removed(self):
        self.post(on_sale=False)
        self.assertFalse(self.at(self.silom, "One").active)

    def test_a_taken_name_is_refused_and_the_rest_saved(self):
        self.make(self.ari, name="One", barcode="X", active=False)
        response = self.post()
        self.assertContains(response, "already exists here (under Removed)")
        self.assertIsNotNone(self.at(self.silom, "Two"))
        self.assertEqual(Product.objects.filter(branch=self.ari, name="One").count(), 1)

    def test_the_page_has_the_pop_up(self):
        response = self.client.get(
            f"{reverse('backoffice:product_bulk_add')}?branch={self.ari.id}")
        self.assertContains(response, 'id="pbDlg"')
        self.assertContains(response, f'value="{self.silom.id}" form="bulkAddForm"')

    def test_picked_branches_apply_to_every_row(self):
        self.post(on_sale=False, on_sale_picked="1", on_sale_branch=[str(self.silom.id)])
        for name in ("One", "Two"):
            self.assertTrue(self.at(self.silom, name).active)
            self.assertFalse(self.at(self.closed, name).active)


# ── Renaming ─────────────────────────────────────────────────────────────────
class RenameEverywhereTests(NameTestCase):

    def setUp(self):
        super().setUp()
        self.add()
        self.mine = self.at(self.ari)
        Product.objects.filter(branch=self.silom).update(price=Decimal("99.00"))
        # One closed-branch copy under Removed: a rename reaches it too.
        Product.objects.filter(branch=self.closed).update(active=False)

    def test_every_copy_is_renamed_without_the_sync_tick(self):
        self.edit(self.mine, name="Cherry Pop")
        for branch in (self.silom, self.closed, self.test):
            self.assertIsNotNone(self.at(branch, "Cherry Pop"), branch.name)
            self.assertIsNone(self.at(branch), branch.name)

    def test_only_the_name_changes_there(self):
        self.edit(self.mine, name="Cherry Pop", price="150.00")
        copy = self.at(self.silom, "Cherry Pop")
        self.assertEqual(copy.price, Decimal("99.00"))
        self.assertFalse(self.at(self.closed, "Cherry Pop").active)

    def test_a_branch_with_a_different_product_under_the_new_name_blocks_it(self):
        self.make(self.silom, name="Cherry Pop", barcode="1")
        response = self.edit(self.mine, name="Cherry Pop")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not renamed")
        self.assertContains(response, "Silom")
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.name, NAME)
        self.assertIsNotNone(self.at(self.closed))  # nothing renamed anywhere

    def test_a_change_of_case_is_not_blocked_by_its_own_copies(self):
        self.edit(self.mine, name="CHERRY MOUSSE POP")
        self.assertEqual(self.at(self.silom).name, "CHERRY MOUSSE POP")

    def test_the_banner_says_where(self):
        response = self.edit(self.mine, name="Cherry Pop", follow=True)
        self.assertContains(response, "Renamed at 4 branches")

    def test_the_form_carries_the_saved_name_for_the_pop_up(self):
        response = self.client.get(
            reverse("backoffice:product_detail", args=[self.mine.id]))
        self.assertContains(response, f'data-saved-name="{NAME}"')
        self.assertContains(response, "This renames the product at every branch")

    def test_quick_edit_does_not_rename(self):
        # Names are read-only there; a posted name is ignored, the rest saves.
        self.client.post(
            f"{reverse('backoffice:product_bulk_edit')}?branch={self.ari.id}", {
                "id": [str(self.mine.id)], "barcode": ["39000"],
                "name": ["Cherry Pop"], "description": [""], "category": [""],
                "unit": [""], "price": ["150.00"], "cost": ["0"],
            })
        self.mine.refresh_from_db()
        self.assertEqual((self.mine.name, self.mine.price), (NAME, Decimal("150.00")))
        self.assertIsNone(self.at(self.silom, "Cherry Pop"))

    def test_quick_edit_shows_the_name_without_a_box(self):
        response = self.client.get(
            f"{reverse('backoffice:product_bulk_edit')}?branch={self.ari.id}")
        self.assertContains(response, NAME)
        self.assertNotContains(response, 'name="name"')


class TestBranchRenameTests(NameTestCase):
    """A rename at a test branch stays at the test branches."""

    def test_a_rename_at_a_test_branch_does_not_reach_real_branches(self):
        mine = self.make(self.test)
        real = [self.make(b) for b in (self.ari, self.silom, self.closed)]
        seeded = [self.make(b) for b in self.seeded]
        response = self.edit(mine, name="Cherry Pop")
        self.assertEqual(response.status_code, 302)
        for p in real:
            p.refresh_from_db()
            self.assertEqual(p.name, NAME, p.branch.name)
        for p in seeded:  # the other test branch follows
            p.refresh_from_db()
            self.assertEqual(p.name, "Cherry Pop")

    def test_a_real_branch_name_does_not_block_a_test_rename(self):
        mine = self.make(self.test)
        self.make(self.silom, name="Cherry Pop", barcode="1")
        response = self.edit(mine, name="Cherry Pop")
        self.assertEqual(response.status_code, 302)


class SyncPageNameConflictTests(NameTestCase):

    def test_a_copy_found_by_id_is_not_renamed_onto_a_taken_name(self):
        source = self.make(self.ari, name="New Name", barcode="777")
        self.make(self.silom, name="Old Name", barcode="777")
        self.make(self.silom, name="New Name", barcode="888", active=False)
        _, action, _ = catalog.plan_product(self.silom, source)
        # Found by name first now — the removed "New Name" — so no rename.
        self.assertIn(action, ("update", "same"))
        dest, _, _ = catalog.plan_product(self.silom, source)
        self.assertEqual(dest.name, "New Name")


# ── The till ─────────────────────────────────────────────────────────────────
class TillTests(NameTestCase):

    def setUp(self):
        super().setUp()
        staff = Staff.objects.create(
            name="Till Admin", email="tillname@id.local", password_hash="x", role="admin")
        staff.branches.add(self.ari)
        session = BranchSession.objects.create(
            token="nam0" * 9, branch=self.ari, staff=staff)
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {session.token}"}
        self.product = self.make(self.ari)

    def api(self, method, path, body=None):
        return getattr(self.client, method)(
            path, body or {}, content_type="application/json", **self.auth)

    def test_adding_is_refused_with_a_reason(self):
        response = self.api("post", "/api/products",
                            {"name": "Till Cake", "price": 10, "barcode": "T1"})
        self.assertEqual(response.status_code, 403)
        self.assertIn("backoffice", response.json()["detail"])
        self.assertFalse(Product.objects.filter(name="Till Cake").exists())

    def test_an_installed_till_edit_is_refused(self):
        response = self.api("put", f"/api/products/{self.product.id}",
                            {"name": "Renamed", "price": 12, "is_favorite": True,
                             "barcode": "39000", "image_url": "", "image_base64": ""})
        self.assertEqual(response.status_code, 403)
        self.product.refresh_from_db()
        self.assertEqual(self.product.name, NAME)

    def test_deleting_is_refused(self):
        response = self.api("delete", f"/api/products/{self.product.id}")
        self.assertEqual(response.status_code, 403)
        self.assertTrue(Product.objects.filter(pk=self.product.pk).exists())

    def test_the_favourite_star_still_works(self):
        # The installed till sends exactly this, as a PUT.
        response = self.api("put", f"/api/products/{self.product.id}",
                            {"is_favorite": True})
        self.assertEqual(response.status_code, 200, response.content)
        self.product.refresh_from_db()
        self.assertTrue(self.product.is_favorite)

    def test_the_favourite_star_by_patch(self):
        response = self.api("patch", f"/api/products/{self.product.id}",
                            {"is_favorite": True})
        self.assertEqual(response.status_code, 200)

    def test_reading_still_works(self):
        response = self.api("get", "/api/products")
        self.assertEqual(response.status_code, 200)
        self.assertEqual([p["name"] for p in response.json()], [NAME])


# ── Shopster ─────────────────────────────────────────────────────────────────
class ShopsterTests(NameTestCase):
    """The Shopster endpoint (BIO HOUSE only) keeps the name rule, nothing more."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.bio = Branch.objects.create(name="BIO HOUSE", code="BIO")

    def post(self, **body):
        return self.client.post("/api/shopster/create-product/",
                                {"price": 1, "barcode": "S1", **body},
                                content_type="application/json")

    def test_a_taken_name_is_a_400(self):
        self.make(self.bio, name="Shop Cake", barcode="S0", active=False)
        response = self.post(name="shop cake")
        self.assertEqual(response.status_code, 400)
        self.assertIn("name", response.json())

    def test_it_creates_at_bio_house_only(self):
        self.assertEqual(self.post(name="Shop Cake").status_code, 201)
        self.assertEqual(
            list(Product.objects.filter(name="Shop Cake").values_list("branch__name", flat=True)),
            ["BIO HOUSE"])
