"""Stock-out types: the "This is waste" flag (StockOutReason.is_waste).

Run:
    python manage.py test bravepos.tests.test_stock_out_type_waste \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from importlib import import_module

from django.apps import apps
from django.test import TestCase
from django.urls import reverse

from bravepos import branch_sync
from bravepos.models import (
    DEFAULT_WASTE_STOCK_OUT_REASONS, AuditLog, Branch, Settings, Staff, StockOutReason,
)


class WasteFlagTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.password = "correct-horse-battery"
        admin = Staff(name="Admin", username="waste", email="waste@therollingpinn.com",
                      role="admin", active=True, backoffice_access=True)
        admin.set_password(cls.password)
        admin.save()
        Settings.objects.get_or_create(id="shop")
        Branch.objects.update(active=False)
        cls.westgate = Branch.objects.create(name="Central Westgate")
        cls.silom = Branch.objects.create(name="Silom")

    def setUp(self):
        self.assertTrue(self.client.login(username="waste", password=self.password))
        self.url = reverse("backoffice:stock_out_types") + f"?branch={self.westgate.id}"

    def reason(self, branch, name):
        return StockOutReason.objects.get(branch=branch, name__iexact=name)

    def toggle(self, row, waste, sync=False):
        data = {"is_waste": "1"} if waste else {}
        if sync:
            data["sync_all"] = "1"
        return self.client.post(
            reverse("backoffice:stock_out_type_waste", args=[row.id]), data, follow=True)

    def test_a_new_branch_starts_with_the_four_waste_types(self):
        waste = set(StockOutReason.objects.filter(branch=self.westgate, is_waste=True)
                    .values_list("name", flat=True))
        self.assertEqual(waste, set(DEFAULT_WASTE_STOCK_OUT_REASONS))
        self.assertFalse(self.reason(self.westgate, "Stock Transfer").is_waste)

    def test_migration_ticks_the_defaults_whatever_their_case(self):
        StockOutReason.objects.update(is_waste=False)
        StockOutReason.objects.create(branch=self.silom, name="Courtesy gift")
        self.reason(self.silom, "Expired").__class__.objects.filter(
            branch=self.silom, name="Tasting").update(name="  tasting ")
        mig = import_module("bravepos.migrations.0127_stock_out_reason_is_waste")
        mig.tick_waste(apps, None)
        self.assertTrue(self.reason(self.silom, "  tasting ").is_waste)
        self.assertTrue(self.reason(self.westgate, "Damaged (In-Transit)").is_waste)
        self.assertFalse(self.reason(self.silom, "Courtesy gift").is_waste)
        self.assertFalse(self.reason(self.silom, "Unit Split").is_waste)

    def test_add_page_has_the_checkbox_and_rows_show_the_flag(self):
        page = self.client.get(self.url)
        self.assertContains(page, 'name="is_waste"')
        self.assertContains(page, "This is waste")
        self.assertContains(page, 'aria-label="Expired is waste"')

    def test_adding_a_waste_type_with_sync(self):
        StockOutReason.objects.create(branch=self.silom, name="spoiled")
        res = self.client.post(self.url, {"name": "Spoiled", "is_waste": "1", "sync_all": "1"},
                               follow=True)
        self.assertTrue(self.reason(self.westgate, "Spoiled").is_waste)
        # The branch that already had it is brought in line, not duplicated.
        self.assertTrue(self.reason(self.silom, "spoiled").is_waste)
        self.assertContains(res, "as waste")

    def test_adding_without_the_box_is_not_waste(self):
        self.client.post(self.url, {"name": "Borrow"})
        self.assertFalse(self.reason(self.westgate, "Borrow").is_waste)

    def test_toggle_one_branch(self):
        row = self.reason(self.westgate, "Stock Transfer")
        self.toggle(row, True)
        self.assertTrue(self.reason(self.westgate, "Stock Transfer").is_waste)
        self.assertFalse(self.reason(self.silom, "Stock Transfer").is_waste)
        self.toggle(row, False)
        self.assertFalse(self.reason(self.westgate, "Stock Transfer").is_waste)

    def test_toggle_every_branch_and_audit(self):
        res = self.toggle(self.reason(self.westgate, "Expired"), False, sync=True)
        self.assertFalse(self.reason(self.westgate, "Expired").is_waste)
        self.assertFalse(self.reason(self.silom, "Expired").is_waste)
        self.assertContains(res, "Also changed at Silom")
        self.assertTrue(AuditLog.objects.filter(
            model="StockOutReason", object_id=str(self.reason(self.silom, "Expired").id)).exists())

    def test_toggle_is_post_only(self):
        row = self.reason(self.westgate, "Expired")
        res = self.client.get(reverse("backoffice:stock_out_type_waste", args=[row.id]))
        self.assertEqual(res.status_code, 405)
        self.assertTrue(self.reason(self.westgate, "Expired").is_waste)

    def test_viewer_cannot_change_it(self):
        viewer = Staff(name="V", username="v", email="v@therollingpinn.com",
                       role="viewer", active=True, backoffice_access=True)
        viewer.set_password(self.password)
        viewer.save()
        from django.test import Client
        self.client = Client()
        self.assertTrue(self.client.login(username="v", password=self.password))
        row = self.reason(self.westgate, "Expired")
        self.client.post(reverse("backoffice:stock_out_type_waste", args=[row.id]), {})
        self.assertTrue(self.reason(self.westgate, "Expired").is_waste)

    def test_branch_sync_copies_the_flag(self):
        self.reason(self.westgate, "Unit Split").__class__.objects.filter(
            branch=self.westgate, name="Unit Split").update(is_waste=True)
        ctx = {"sections": ["stock_out"],
               "stock_out": list(StockOutReason.objects.filter(branch=self.westgate))}
        preview = branch_sync.preview_stock_out(self.westgate, self.silom, ctx)
        self.assertIn({"name": "Unit Split", "changes": ["waste"]}, preview["updating"])
        branch_sync.apply_stock_out(self.westgate, self.silom, ctx)
        self.assertTrue(self.reason(self.silom, "Unit Split").is_waste)

    def test_till_api_shows_it_but_cannot_set_it(self):
        from bravepos.serializers import StockOutReasonSerializer
        row = self.reason(self.westgate, "Expired")
        self.assertTrue(StockOutReasonSerializer(row).data["is_waste"])
        s = StockOutReasonSerializer(row, data={"is_waste": False}, partial=True)
        self.assertTrue(s.is_valid())
        s.save()
        self.assertTrue(self.reason(self.westgate, "Expired").is_waste)
