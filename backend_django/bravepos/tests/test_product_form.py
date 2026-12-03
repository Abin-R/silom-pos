"""Saving a product tells you what went wrong instead of 500ing.

On 2026-08-26 one create form was POSTed twice, eleven seconds apart — two
rows in the catalogue, and ten minutes afterwards spent editing both.  That
was answered with a warning that a second Save let through.  Since a
product's name became what matches it at every branch, a branch has one
product per name (Removed ones included) and the second save is refused.

The other half is the fields themselves.  Every one of them went straight from
``request.POST`` to the column: ``Decimal("ten")`` raises, ``Decimal("NaN")``
does not raise but overflows the column, a 201-character description does not
fit ``varchar(200)``, and the Description box invited 5000 of them.  Each of
those is a 500 that takes every other field the admin typed with it.

Run:
    python manage.py test bravepos.tests.test_product_form \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import itertools
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bravepos.models import Branch, Product, Settings, Staff

_shopster_ids = itertools.count(1000)


class ProductFormTestCase(TestCase):
    """A signed-in admin and two branches to save products into."""

    @classmethod
    def setUpTestData(cls):
        cls.password = "correct-horse-battery"
        cls.admin = Staff(
            name="Product Form Admin", username="productform",
            email="productform@therollingpinn.com", role="admin",
            active=True, backoffice_access=True,
        )
        cls.admin.set_password(cls.password)
        cls.admin.save()
        Settings.objects.get_or_create(id="shop")
        cls.branch = Branch.objects.create(name="Ari", code="ARI")
        cls.other = Branch.objects.create(name="Zebra Branch", code="ZEB")

    def setUp(self):
        self.assertTrue(
            self.client.login(username="productform", password=self.password))

    # ── helpers ─────────────────────────────────────────────────────────────

    def form(self, **overrides):
        """A minimally valid product form, before the field under test."""
        # A fresh Shopster ID each call: it is required and unique, and these
        # tests are about names and fields, so each POST is its own product.
        data = {"name": "Cherry Mousse Pop", "price": "120.00",
                "barcode": f"T{next(_shopster_ids)}"}
        data.update(overrides)
        return data

    def post_new(self, branch=None, follow=False, **overrides):
        """POST the create form.

        ``follow`` lands on the page the save redirects to — which is where
        the confirmation banner is rendered, and rendering is what clears it
        from the session.  A test that leaves a message unrendered carries it
        into its next request.
        """
        url = reverse("backoffice:product_new")
        branch = self.branch if branch is None else branch
        return self.client.post(
            f"{url}?branch={branch.id}", self.form(**overrides), follow=follow)

    def here(self, branch=None):
        """Products at ``branch`` (this one by default).  A new product is
        created at every branch now, so counting all rows counts copies."""
        return Product.objects.filter(branch=branch or self.branch)

    def assertNotSaved(self, response, *, count=0):
        """The form came back rather than redirecting, and nothing was written."""
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.here().count(), count)


class DuplicateProductTests(ProductFormTestCase):
    """A branch has one product per name: a second save of it is refused."""

    def test_first_save_creates_the_product(self):
        response = self.post_new()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.here().count(), 1)

    def test_resubmitting_the_same_form_does_not_create_a_second(self):
        self.post_new()
        response = self.post_new()
        self.assertNotSaved(response, count=1)
        self.assertContains(response, "this name is taken")

    def test_the_refusal_names_the_product_already_there(self):
        self.post_new()
        response = self.post_new()
        existing = self.here().get()
        self.assertContains(response, str(existing.id))
        self.assertContains(response, "Ari")

    def test_the_old_confirm_no_longer_lets_a_second_through(self):
        self.post_new()
        response = self.post_new(confirm_duplicate="1")
        self.assertNotSaved(response, count=1)

    def test_the_match_ignores_case_and_surrounding_space(self):
        self.post_new()
        response = self.post_new(name="  cherry mousse pop  ")
        self.assertNotSaved(response, count=1)

    def test_a_removed_product_holds_its_name_and_is_offered_back(self):
        self.post_new()
        self.here().update(active=False)
        response = self.post_new()
        self.assertNotSaved(response, count=1)
        self.assertContains(response, "under Removed")
        self.assertContains(response, "Restore")

    def test_another_branch_already_has_it_as_a_copy(self):
        self.post_new()
        # Created there too, so adding it there again is the same refusal.
        self.assertEqual(self.here(self.other).count(), 1)
        response = self.post_new(branch=self.other)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "this name is taken")

    def test_a_different_name_saves_straight_away(self):
        self.post_new()
        response = self.post_new(name="Cherry Mousse Pop Large")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.here().count(), 2)

    def test_a_product_is_not_a_duplicate_of_itself(self):
        self.post_new()
        product = self.here().get()
        response = self.client.post(
            reverse("backoffice:product_detail", args=[product.id]),
            self.form(price="130.00"))
        self.assertEqual(response.status_code, 302)
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("130.00"))

    def test_renaming_onto_a_name_already_taken_is_refused(self):
        self.post_new()
        self.post_new(name="Cherry Mousse Pop Large")
        large = self.here().get(name="Cherry Mousse Pop Large")
        response = self.client.post(
            reverse("backoffice:product_detail", args=[large.id]), self.form())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "this name is taken")
        large.refresh_from_db()
        self.assertEqual(large.name, "Cherry Mousse Pop Large")


class ProductFieldLimitTests(ProductFormTestCase):
    """Anything the column cannot hold is a form error, not an error page."""

    def test_a_name_longer_than_the_column_is_refused(self):
        response = self.post_new(name="x" * 201)
        self.assertNotSaved(response)
        self.assertContains(response, "the most that fits is 200")

    def test_a_name_at_the_limit_saves(self):
        response = self.post_new(name="x" * 200)
        self.assertEqual(response.status_code, 302)

    def test_a_description_longer_than_the_column_is_refused(self):
        response = self.post_new(name_th="ก" * 201)
        self.assertNotSaved(response)
        self.assertContains(response, "Description is 201 characters")

    def test_the_description_box_no_longer_invites_5000_characters(self):
        response = self.client.get(
            f"{reverse('backoffice:product_new')}?branch={self.branch.id}")
        # The box and its counter both used to say 5000, against a column that
        # holds 200.  Asserted on the attribute and the counter rather than on
        # the bare number, which also appears in the comment explaining why.
        self.assertNotContains(response, 'maxlength="5000"')
        self.assertNotContains(response, "(0/5000)")
        self.assertContains(response, 'maxlength="200"')
        self.assertContains(response, "(0/200)")

    def test_an_over_long_sku_is_refused(self):
        response = self.post_new(sku="S" * 65)
        self.assertNotSaved(response)
        self.assertContains(response, "SKU is 65 characters")

    def test_an_over_long_barcode_is_refused(self):
        response = self.post_new(barcode="8" * 65)
        self.assertNotSaved(response)
        self.assertContains(response, "Barcode is 65 characters")

    def test_a_blank_name_is_refused(self):
        response = self.post_new(name="   ")
        self.assertNotSaved(response)
        self.assertContains(response, "Product name is required")


class ProductNumberFieldTests(ProductFormTestCase):
    """The numeric fields parse without raising, whatever is posted."""

    def test_a_price_that_is_not_a_number_is_refused(self):
        response = self.post_new(price="ten baht")
        self.assertNotSaved(response)
        self.assertContains(response, "Price must be a number")

    def test_nan_is_refused(self):
        # Decimal("NaN") does not raise — it survives to the column and dies
        # there, which is the same 500 by a longer route.
        response = self.post_new(price="NaN")
        self.assertNotSaved(response)
        self.assertContains(response, "Price must be a number")

    def test_infinity_is_refused(self):
        response = self.post_new(price="Infinity")
        self.assertNotSaved(response)

    def test_a_price_past_the_column_is_refused(self):
        response = self.post_new(price="100000000")
        self.assertNotSaved(response)
        self.assertContains(response, "Price can&#x27;t be more than")

    def test_a_price_at_the_limit_saves(self):
        response = self.post_new(price="99999999.99")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.here().get().price, Decimal("99999999.99"))

    def test_a_posted_stock_count_is_ignored(self):
        response = self.post_new(stock="50")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.here().get().stock, 0)

    def test_blank_numbers_stay_at_zero(self):
        response = self.post_new(price="", cost="", stock="", par_level="")
        self.assertEqual(response.status_code, 302)
        product = self.here().get()
        self.assertEqual(product.price, Decimal("0"))
        self.assertEqual(product.stock, 0)


class RefusedSaveKeepsTheTypingTests(ProductFormTestCase):
    """A refused save must not cost the admin the rest of the form."""

    def test_the_other_fields_come_back_as_typed(self):
        response = self.post_new(
            name="Cherry Mousse Pop", price="ten baht", sku="BK-001",
            barcode="8850123456789", cost="45.50")
        self.assertNotSaved(response)
        for typed in ("Cherry Mousse Pop", "BK-001", "8850123456789", "45.50"):
            self.assertContains(response, typed)

    def test_a_refused_edit_leaves_the_stored_product_alone(self):
        self.post_new()
        product = self.here().get()
        response = self.client.post(
            reverse("backoffice:product_detail", args=[product.id]),
            self.form(name="Renamed", price="ten baht"))
        self.assertEqual(response.status_code, 200)
        product.refresh_from_db()
        self.assertEqual(product.name, "Cherry Mousse Pop")
        self.assertEqual(product.price, Decimal("120.00"))

    def test_a_refused_edit_shows_the_attempted_values(self):
        self.post_new()
        product = self.here().get()
        response = self.client.post(
            reverse("backoffice:product_detail", args=[product.id]),
            self.form(name="Renamed", price="ten baht"))
        self.assertContains(response, "Renamed")


class SavedProductSaysSoTests(ProductFormTestCase):
    """A save that worked has to look different from one that did not.

    Both forms redirect to the product's own page, which is what a *refused*
    save renders too, minus a red banner — same fields, same values, nothing
    that says the write happened.  The admin's only way to check was to open
    the catalogue and look, and the alternative they actually took was to
    press Save again: that is how one product got created twice on 26 August
    (see `DuplicateProductTests`).  The name rule refuses the second press;
    this catches the doubt that causes it.
    """

    def test_creating_a_product_confirms_it(self):
        response = self.post_new(follow=True)
        self.assertContains(
            response, "Cherry Mousse Pop was added to the catalogue.")

    def test_saving_an_edit_confirms_it(self):
        self.post_new(follow=True)
        product = self.here().get()
        response = self.client.post(
            reverse("backoffice:product_detail", args=[product.id]),
            self.form(price="130.00"), follow=True)
        self.assertContains(response, "Cherry Mousse Pop was saved.")
        product.refresh_from_db()
        self.assertEqual(product.price, Decimal("130.00"))

    def test_a_refused_save_does_not_claim_it_saved(self):
        response = self.post_new(price="ten baht")
        self.assertNotSaved(response)
        self.assertNotContains(response, "added to the catalogue")

    def test_the_name_refusal_is_not_a_confirmation(self):
        self.post_new(follow=True)
        response = self.post_new()
        self.assertEqual(self.here().count(), 1)
        self.assertNotContains(response, "added to the catalogue")
