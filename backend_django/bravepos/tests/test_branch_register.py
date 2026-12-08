"""Branch register: master fields, history tables (phone numbers included),
the Branches list tabs and the shopify CSV importer.

Run:
    python manage.py test bravepos.tests.test_branch_register \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import os
import tempfile
from datetime import date, timedelta
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bravepos.models import (
    Branch, BranchLocation, BranchManager, BranchPhone, BranchPosHistory, Settings, Staff,
    branch_register_status,
)


class StatusRuleTests(TestCase):
    def test_boundaries_are_inclusive(self):
        d = date(2026, 3, 1)
        self.assertEqual(branch_register_status(None, None, d), "")
        self.assertEqual(branch_register_status(date(2026, 3, 2), None, d), "Upcoming")
        self.assertEqual(branch_register_status(d, None, d), "Active")
        self.assertEqual(branch_register_status(date(2026, 1, 1), d, d), "Active")
        self.assertEqual(branch_register_status(date(2026, 1, 1), date(2026, 2, 28), d), "Closed")

    def test_queryset_filter_agrees_with_the_property(self):
        today = timezone.localdate()
        Branch.objects.create(name="R Up", open_date=today + timedelta(days=3))
        Branch.objects.create(name="R Act", open_date=today, close_date=today)
        Branch.objects.create(name="R Closed", open_date=today - timedelta(days=9),
                              close_date=today - timedelta(days=1))
        Branch.objects.create(name="R None")
        for status in ("Upcoming", "Active", "Closed", ""):
            names = set(Branch.objects.filter(name__startswith="R ")
                        .with_register_status(status).values_list("name", flat=True))
            expected = {b.name for b in Branch.objects.filter(name__startswith="R ")
                        if b.register_status == status}
            self.assertEqual(names, expected, status)


class _Admin(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.password = "correct-horse-battery"
        cls.admin = Staff(name="Reg Admin", username="regadmin", email="regadmin@therollingpinn.com",
                          role="admin", active=True, backoffice_access=True)
        cls.admin.set_password(cls.password)
        cls.admin.save()
        Settings.objects.get_or_create(id="shop")

    def setUp(self):
        self.assertTrue(self.client.login(username="regadmin", password=self.password))


class BranchFormHistoryTests(_Admin):
    def setUp(self):
        super().setUp()
        self.b = Branch.objects.create(name="Reg Bio", code="BIO")

    def _form(self, **extra):
        data = {
            "name": "Reg Bio", "code": "BIO", "tax_id": "", "pos_id": "",
            "address": "", "phone": "", "logo_url": "",
            "open_time": "09:00", "close_time": "22:00",
            "peak_account_code": "BSV003", "active": "on",
            "payment_mode": "test", "beam_merchant_id": "", "beam_api_key": "",
            "beam_card_fee_percent": "3.65", "omise_public_key": "",
            "omise_secret_key": "", "omise_fee_percent": "3.65",
            "register_panel": "1", "branch_code": "BR-2026-0001", "region": "BKK",
            "branch_type": "Pop-Up", "location_type": "Community_Mall",
            "delivery_platform": "Grab", "open_date": "2026-01-05", "close_date": "",
            "silom_branch_id": "abc123",
        }
        data.update(extra)
        return data

    def _post(self, data):
        return self.client.post(reverse("backoffice:branch_detail", args=[self.b.id]), data)

    def test_register_fields_and_new_history_rows_save(self):
        r = self._post(self._form(**{
            "loc__id": [""], "loc__floor": ["2"], "loc__zone": ["Public Market"],
            "loc__open_date": ["2026-01-05"], "loc__close_date": [""],
            "mgr__id": ["", ""], "mgr__manager_name": ["Kai", ""], "mgr__manager_email": ["kai@x.com", ""],
            "mgr__manager_phone": ["0812345678", ""], "mgr__start_date": ["2026-01-05", ""],
            "mgr__end_date": ["", ""],
            "pos__id": [""], "pos__pos_name": ["Bio"], "pos__pos_type": ["BravePOS"],
            "pos__start_date": ["2026-01-05"], "pos__end_date": [""],
        }))
        self.assertEqual(r.status_code, 302, getattr(r, "context", None) and r.context.get("form_errors"))
        self.b.refresh_from_db()
        self.assertEqual(self.b.branch_code, "BR-2026-0001")
        self.assertEqual(self.b.location_type, "Community_Mall")
        self.assertEqual(self.b.open_date, date(2026, 1, 5))
        self.assertEqual(self.b.code, "BIO")  # existing field untouched
        self.assertEqual(BranchLocation.objects.filter(branch=self.b).count(), 1)
        self.assertEqual(BranchManager.objects.filter(branch=self.b).count(), 1)  # blank row skipped
        self.assertEqual(BranchPosHistory.objects.get(branch=self.b).pos_type, "BravePOS")

    def test_saved_row_is_updated_and_a_missing_row_is_kept(self):
        keep = BranchManager.objects.create(branch=self.b, manager_name="Ploy")
        edit = BranchManager.objects.create(branch=self.b, manager_name="Kai")
        r = self._post(self._form(**{
            "mgr__id": [str(edit.pk)], "mgr__manager_name": ["Kai B"], "mgr__manager_email": [""],
            "mgr__manager_phone": [""], "mgr__start_date": [""], "mgr__end_date": ["2026-02-01"],
        }))
        self.assertEqual(r.status_code, 302)
        edit.refresh_from_db()
        self.assertEqual((edit.manager_name, edit.end_date), ("Kai B", date(2026, 2, 1)))
        self.assertTrue(BranchManager.objects.filter(pk=keep.pk).exists())

    def test_emptying_a_saved_row_is_refused(self):
        row = BranchPosHistory.objects.create(branch=self.b, pos_name="Bio", pos_type="SilomPOS")
        r = self._post(self._form(**{
            "pos__id": [str(row.pk)], "pos__pos_name": [""], "pos__pos_type": [""],
            "pos__start_date": [""], "pos__end_date": [""],
        }))
        self.assertEqual(r.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.pos_name, "Bio")

    def test_a_bad_row_rolls_back_the_whole_save(self):
        r = self._post(self._form(**{
            "branch_code": "BR-NEW",
            "mgr__id": [""], "mgr__manager_name": ["Kai"], "mgr__manager_email": ["not-an-email"],
            "mgr__manager_phone": [""], "mgr__start_date": ["2026-03-01"], "mgr__end_date": ["2026-02-01"],
        }))
        self.assertEqual(r.status_code, 200)
        self.b.refresh_from_db()
        self.assertEqual(self.b.branch_code, "")
        self.assertFalse(BranchManager.objects.filter(branch=self.b).exists())
        errors = " ".join(r.context["form_errors"])
        self.assertIn("not a valid email", errors)
        self.assertIn("end date is before", errors)

    def test_another_branchs_row_id_is_refused(self):
        other = Branch.objects.create(name="Reg Other")
        row = BranchManager.objects.create(branch=other, manager_name="Not yours")
        r = self._post(self._form(**{
            "mgr__id": [str(row.pk)], "mgr__manager_name": ["Hijack"], "mgr__manager_email": [""],
            "mgr__manager_phone": [""], "mgr__start_date": [""], "mgr__end_date": [""],
        }))
        self.assertEqual(r.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.manager_name, "Not yours")

    def test_duplicate_branch_code_is_a_form_error(self):
        Branch.objects.create(name="Reg Other", branch_code="BR-2026-0001")
        r = self._post(self._form())
        self.assertEqual(r.status_code, 200)
        self.assertIn("already belongs to Reg Other", " ".join(r.context["form_errors"]))

    def test_gp_rate_and_fix_save_show_and_clear(self):
        from decimal import Decimal
        self.assertEqual(self._post(self._form(gp_rate="25", gp_fix="15,000.5")).status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual((self.b.gp_rate, self.b.gp_fix), (Decimal("25.00"), Decimal("15000.50")))
        r = self.client.get(reverse("backoffice:branch_detail", args=[self.b.id]))
        self.assertContains(r, 'name="gp_rate" value="25.00"')
        self.assertContains(r, 'name="gp_fix" value="15000.50"')
        # Blank is "not set", not 0.
        self.assertEqual(self._post(self._form(gp_rate="", gp_fix="")).status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual((self.b.gp_rate, self.b.gp_fix), (None, None))

    def test_bad_gp_values_are_form_errors(self):
        for extra in ({"gp_rate": "abc"}, {"gp_rate": "101"}, {"gp_rate": "-1"},
                      {"gp_fix": "-5"}, {"gp_fix": "nan"}):
            r = self._post(self._form(**extra))
            self.assertEqual(r.status_code, 200, extra)
            self.assertIn("must be a number", " ".join(r.context["form_errors"]))
        self.b.refresh_from_db()
        self.assertIsNone(self.b.gp_rate)

    def test_a_post_without_the_register_panel_leaves_the_fields_alone(self):
        self.b.branch_code, self.b.region = "BR-KEEP", "BKK"
        self.b.save()
        data = self._form()
        del data["register_panel"]
        data.update(branch_code="", region="")
        self.assertEqual(self._post(data).status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual((self.b.branch_code, self.b.region), ("BR-KEEP", "BKK"))

    def test_edit_page_renders_history(self):
        BranchManager.objects.create(branch=self.b, manager_name="Kai")
        r = self.client.get(reverse("backoffice:branch_detail", args=[self.b.id]))
        self.assertContains(r, "Branch register")
        self.assertContains(r, 'value="Kai"')


class BranchListTabTests(_Admin):
    def setUp(self):
        super().setUp()
        today = timezone.localdate()
        self.a = Branch.objects.create(name="Tab Alpha", branch_code="BR-1", region="BKK",
                                       branch_type="Pop-Up", location_type="Mall",
                                       open_date=today - timedelta(days=10))
        self.b = Branch.objects.create(name="Tab Beta", branch_code="BR-2", region="Upcountry",
                                       branch_type="Permanent", open_date=today + timedelta(days=5),
                                       active=False)
        BranchManager.objects.create(branch=self.a, manager_name="Kai", start_date=today - timedelta(days=10))
        BranchManager.objects.create(branch=self.b, manager_name="Ploy", start_date=today - timedelta(days=90),
                                     end_date=today - timedelta(days=30))
        BranchPosHistory.objects.create(branch=self.a, pos_name="Alpha", pos_type="BravePOS")

    def _names(self, **params):
        r = self.client.get(reverse("backoffice:branch_list"), params)
        self.assertEqual(r.status_code, 200)
        return [row.name for row in r.context["rows"] if row.name.startswith("Tab ")]

    def test_directory_is_the_default_tab(self):
        r = self.client.get(reverse("backoffice:branch_list"))
        self.assertEqual(r.context["tab"], "directory")
        self.assertContains(r, "Tab Alpha")

    def test_directory_filters(self):
        self.assertEqual(self._names(region="BKK"), ["Tab Alpha"])
        self.assertEqual(self._names(branch_type="Permanent"), ["Tab Beta"])
        self.assertEqual(self._names(location_type="Mall"), ["Tab Alpha"])
        self.assertEqual(self._names(status="Upcoming"), ["Tab Beta"])
        self.assertEqual(self._names(status="Active"), ["Tab Alpha"])
        self.assertEqual(self._names(pos_type="BravePOS"), ["Tab Alpha"])
        self.assertEqual(self._names(manager="Kai"), ["Tab Alpha"])
        self.assertEqual(self._names(manager="Ploy"), [])  # Ploy's assignment has ended
        self.assertEqual(self._names(till="off"), ["Tab Beta"])
        self.assertEqual(self._names(q="br-2"), ["Tab Beta"])

    def test_directory_csv(self):
        r = self.client.get(reverse("backoffice:branch_list"), {"region": "BKK", "format": "csv"})
        body = r.content.decode("utf-8-sig")
        self.assertIn("Tab Alpha", body)
        self.assertIn("Kai", body)
        self.assertNotIn("Tab Beta", body)

    def test_history_tabs(self):
        r = self.client.get(reverse("backoffice:branch_list"), {"tab": "managers"})
        self.assertEqual({x.manager_name for x in r.context["rows"]}, {"Kai", "Ploy"})
        r = self.client.get(reverse("backoffice:branch_list"), {"tab": "managers", "current": "1"})
        self.assertEqual({x.manager_name for x in r.context["rows"]}, {"Kai"})
        r = self.client.get(reverse("backoffice:branch_list"), {"tab": "pos", "pos_type": "BravePOS"})
        self.assertEqual([x.pos_name for x in r.context["rows"]], ["Alpha"])
        r = self.client.get(reverse("backoffice:branch_list"), {"tab": "managers", "format": "csv"})
        self.assertIn("Ploy", r.content.decode("utf-8-sig"))

    def test_phone_number_history_tab(self):
        today = timezone.localdate()
        BranchPhone.objects.create(branch=self.a, phone_number="02-111-1111")
        BranchPhone.objects.create(branch=self.a, phone_number="089-333-3333", phone_type="WiFi")
        BranchPhone.objects.create(branch=self.b, phone_number="02-000-0000",
                                   end_date=today - timedelta(days=1))
        url = reverse("backoffice:branch_list")
        r = self.client.get(url, {"tab": "phones"})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Phone number history")
        self.assertContains(r, "Wi-Fi router SIM")
        self.assertEqual({x.phone_number for x in r.context["rows"]},
                         {"02-111-1111", "089-333-3333", "02-000-0000"})
        r = self.client.get(url, {"tab": "phones", "phone_type": "WiFi"})
        self.assertEqual([x.phone_number for x in r.context["rows"]], ["089-333-3333"])
        r = self.client.get(url, {"tab": "phones", "current": "1"})
        self.assertNotIn("02-000-0000", {x.phone_number for x in r.context["rows"]})
        r = self.client.get(url, {"tab": "phones", "q": "333"})
        self.assertEqual([x.phone_number for x in r.context["rows"]], ["089-333-3333"])
        body = self.client.get(url, {"tab": "phones", "format": "csv"}).content.decode("utf-8-sig")
        self.assertIn("Wi-Fi router SIM", body)
        self.assertIn("Tab Alpha", body)

    def test_sales_tab_still_renders_and_old_date_links_land_on_it(self):
        r = self.client.get(reverse("backoffice:branch_list"), {"from": "2026-11-01", "to": "2026-11-28"})
        self.assertEqual(r.context["tab"], "sales")
        self.assertContains(r, "Net sales")
        self.assertContains(r, "Cash variance")
        names = [b.name for b in r.context["branches_all"]]
        self.assertIn("Tab Alpha", names)
        self.assertNotIn("Tab Beta", names)  # till login off and no sales


class ImporterTests(TestCase):
    def setUp(self):
        Settings.objects.get_or_create(id="shop")
        self.dir = tempfile.mkdtemp()
        self.existing = Branch.objects.create(name="Central World", code="CW", region="BKK")

    def _csv(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8-sig") as fh:
            fh.write(text)
        return path

    def _run(self, apply):
        args = [
            "--master", self._csv("m.csv",
                "Branch code,Branch name,Branch region,Branch type,Location type,Delivery platform,"
                "Open date,Close date,Status,Silom branch id\n"
                "BR-1,CentralWorld,Upcountry,Pop-Up,Community Mall,Grab,2026-01-05,,Active,s1\n"
                "BR-2,Mega Bangna,BKK,Permanent,Mall,No,2025-11-01,2026-01-31,Closed,s2\n"),
            "--details", self._csv("d.csv",
                "Branch ID,Branch name,Floor,Zone,Open date,Close date\n"
                "BR-1,CentralWorld,2,Public Market,2026-01-05,\n"),
            "--managers", self._csv("mg.csv",
                "Branch ID,Branch name,Manager name,Manager email,Manager phone,Start date,End date\n"
                "BR-1,CentralWorld,Kai,kai@x.com,0811111111,2026-01-05,\n"
                "BR-2,Mega Bangna,Ploy,,,2025-11-01,2026-01-31\n"),
            "--pos", self._csv("p.csv",
                "Branch ID,Branch name,Pos name,Pos type,Start date,End date\n"
                "BR-1,CentralWorld,Central World,BravePOS,2026-03-01,\n"
                "BR-9,Ghost,Ghost,SilomPOS,,\n"),
        ]
        if apply:
            args.append("--apply")
        out = StringIO()
        call_command("import_branch_register", *args, stdout=out)
        return out.getvalue()

    def test_dry_run_writes_nothing(self):
        before = Branch.objects.count()
        out = self._run(apply=False)
        self.assertIn("Dry run", out)
        self.assertEqual(Branch.objects.count(), before)
        self.existing.refresh_from_db()
        self.assertEqual(self.existing.branch_code, "")
        self.assertFalse(BranchManager.objects.exists())

    def test_apply_matches_fills_blanks_creates_and_never_overwrites(self):
        out = self._run(apply=True)
        self.existing.refresh_from_db()
        # Matched by the BravePOS POS name; blank fields filled, existing kept.
        self.assertEqual(self.existing.branch_code, "BR-1")
        self.assertEqual(self.existing.location_type, "Community_Mall")
        self.assertEqual(self.existing.region, "BKK")
        self.assertEqual((self.existing.name, self.existing.code, self.existing.active),
                         ("Central World", "CW", True))
        self.assertIn("region is \"BKK\" here", out)
        # Unmatched → created, till login off.
        mega = Branch.objects.get(branch_code="BR-2")
        self.assertEqual((mega.name, mega.active, mega.register_status), ("Mega Bangna", False, "Closed"))
        self.assertEqual(BranchManager.objects.get(branch=mega).manager_name, "Ploy")
        self.assertEqual(BranchLocation.objects.get(branch=self.existing).zone, "Public Market")
        self.assertIn("BR-9", out)  # history row for an unknown branch reported

    def test_rerun_adds_nothing_twice(self):
        self._run(apply=True)
        counts = (Branch.objects.count(), BranchManager.objects.count(),
                  BranchPosHistory.objects.count(), BranchLocation.objects.count())
        self._run(apply=True)
        self.assertEqual(counts, (Branch.objects.count(), BranchManager.objects.count(),
                                  BranchPosHistory.objects.count(), BranchLocation.objects.count()))


class PaymentPanelHiddenTests(_Admin):
    """With the branch form's Payment panel off, payment is managed on the
    server only: the page doesn't show it and a POST can't change it."""

    def setUp(self):
        super().setUp()
        self.b = Branch.objects.create(name="Pay Hidden")
        Branch.objects.filter(pk=self.b.pk).update(
            beam_merchant_id="m_live_1", beam_api_key="live-key", beam_sandbox=False,
            omise_public_key="pkey_abc", omise_secret_key="skey_abc")
        self.b.refresh_from_db()

    def _base(self):
        return {"name": "Pay Hidden", "code": "", "tax_id": "", "pos_id": "", "address": "",
                "phone": "", "logo_url": "", "open_time": "09:00", "close_time": "22:00",
                "peak_account_code": "BSV003", "active": "on"}

    def test_the_edit_page_has_no_payment_panel(self):
        r = self.client.get(reverse("backoffice:branch_detail", args=[self.b.id]))
        self.assertNotContains(r, 'name="payment_mode"')
        self.assertNotContains(r, 'name="beam_api_key"')

    def test_saving_without_payment_fields_keeps_the_config(self):
        r = self.client.post(reverse("backoffice:branch_detail", args=[self.b.id]), self._base())
        self.assertEqual(r.status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual((self.b.beam_merchant_id, self.b.beam_api_key, self.b.beam_sandbox,
                          self.b.omise_secret_key),
                         ("m_live_1", "live-key", False, "skey_abc"))

    def test_a_posted_payment_change_is_ignored(self):
        data = self._base()
        data.update(payment_mode="test", beam_merchant_id="attacker", beam_api_key="attacker-key",
                    beam_api_key_clear="on", omise_secret_key="skey_test_x")
        self.assertEqual(self.client.post(
            reverse("backoffice:branch_detail", args=[self.b.id]), data).status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual((self.b.beam_merchant_id, self.b.beam_api_key, self.b.beam_sandbox),
                         ("m_live_1", "live-key", False))

    def test_a_new_branch_still_gets_the_template_credentials(self):
        s = Settings.objects.get(id="shop")
        s.beam_merchant_id, s.beam_api_key, s.beam_sandbox = "m_tpl", "tpl-key", True
        s.save()
        data = self._base()
        data["name"] = "Pay New"
        self.assertEqual(self.client.post(reverse("backoffice:branch_new"), data).status_code, 302)
        new = Branch.objects.get(name="Pay New")
        self.assertEqual((new.beam_merchant_id, new.beam_api_key, new.beam_sandbox),
                         ("m_tpl", "tpl-key", True))


class TillFollowsTheDatesTests(_Admin):
    """The till lists a branch, and lets staff sign in to it, only from its
    open date through its close date. Nothing is written as the days pass."""

    def setUp(self):
        super().setUp()
        t = timezone.localdate()
        day = timedelta(days=1)
        self.undated = Branch.objects.create(name="Till Undated")
        self.open_today = Branch.objects.create(name="Till Opens Today", open_date=t)
        self.last_day = Branch.objects.create(name="Till Last Day", open_date=t - 30 * day, close_date=t)
        self.no_open = Branch.objects.create(name="Till Close Only", close_date=t + day)
        self.closed = Branch.objects.create(name="Till Closed", open_date=t - 30 * day, close_date=t - day)
        self.closed_no_open = Branch.objects.create(name="Till Closed No Open", close_date=t - day)
        self.upcoming = Branch.objects.create(name="Till Upcoming", open_date=t + day)
        self.off = Branch.objects.create(name="Till Off", active=False)

    def _till_list(self):
        r = self.client.get("/api/branches", {"active": "true"})
        self.assertEqual(r.status_code, 200)
        return {b["name"] for b in r.json() if b["name"].startswith("Till ")}

    def test_till_list_follows_the_dates(self):
        self.assertEqual(self._till_list(), {
            "Till Undated", "Till Opens Today", "Till Last Day", "Till Close Only"})

    def test_switch_is_not_written_and_moving_the_date_brings_it_back(self):
        self.closed.refresh_from_db()
        self.assertTrue(self.closed.active)
        self.closed.close_date = timezone.localdate() + timedelta(days=7)
        self.closed.save()
        self.assertIn("Till Closed", self._till_list())

    def test_the_unfiltered_feed_still_lists_every_branch(self):
        r = self.client.get("/api/branches")
        names = {b["name"] for b in r.json() if b["name"].startswith("Till ")}
        self.assertIn("Till Closed", names)
        self.assertIn("Till Upcoming", names)

    def _cashier(self, branch):
        return Staff.objects.filter(role="cashier", branches=branch).first()

    def test_sign_in_is_refused_outside_the_dates(self):
        for branch, ok in ((self.closed, False), (self.upcoming, False), (self.last_day, True)):
            users = self.client.get("/api/auth/branch-users", {"branch_id": str(branch.id)})
            self.assertEqual(users.status_code, 200 if ok else 404, branch.name)
            cashier = self._cashier(branch)
            r = self.client.post("/api/auth/pin-login", {
                "staff_id": str(cashier.id), "pin": "0000", "branch_id": str(branch.id),
            }, content_type="application/json")
            if ok:
                self.assertEqual(r.status_code, 200, r.content)
            else:
                self.assertEqual(r.status_code, 404, branch.name)

    def test_backoffice_shows_hidden_by_dates(self):
        r = self.client.get(reverse("backoffice:branch_list"), {"till": "dates"})
        names = {b.name for b in r.context["rows"] if b.name.startswith("Till ")}
        self.assertEqual(names, {"Till Closed", "Till Closed No Open", "Till Upcoming"})
        self.assertContains(r, "Hidden by dates")
        r = self.client.get(reverse("backoffice:branch_list"), {"till": "on"})
        names = {b.name for b in r.context["rows"] if b.name.startswith("Till ")}
        self.assertEqual(names, {"Till Undated", "Till Opens Today", "Till Last Day", "Till Close Only"})
        page = self.client.get(reverse("backoffice:branch_detail", args=[self.closed.id]))
        self.assertContains(page, "Hidden on the tills right now")


class BranchFormHeaderTests(_Admin):
    """Add and edit are about one branch and no date range: the header shows
    neither the branch picker nor the dates."""

    def test_no_branch_picker_or_dates_on_add_and_edit(self):
        b = Branch.objects.create(name="Header Branch")
        Branch.objects.create(name="Header Other")
        for url in (reverse("backoffice:branch_new"),
                    reverse("backoffice:branch_detail", args=[b.id])):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.context["hide_branch"])
            self.assertTrue(r.context["hide_dates"])
            self.assertNotContains(r, 'aria-label="Branch" data-spick')
            self.assertNotContains(r, 'name="from"')

    def test_no_logo_field_and_a_posted_logo_is_ignored(self):
        b = Branch.objects.create(name="Logo Branch", logo_url="https://old.example/logo.png")
        r = self.client.get(reverse("backoffice:branch_detail", args=[b.id]))
        self.assertNotContains(r, 'name="logo_url"')
        self.assertNotContains(r, 'name="phone"')
        self.client.post(reverse("backoffice:branch_detail", args=[b.id]), {
            "name": "Logo Branch", "open_time": "09:00", "close_time": "22:00",
            "peak_account_code": "BSV003", "active": "on",
            "logo_url": "https://new.example/logo.png", "phone": "0999999999",
        })
        b.refresh_from_db()
        self.assertEqual(b.logo_url, "https://old.example/logo.png")
        self.assertEqual(b.phone, "")


class PhoneHistoryTests(_Admin):
    """The branch's phone numbers are a dated history like POS history;
    ``Branch.phone`` carries the shop phone in force today."""

    def setUp(self):
        super().setUp()
        self.t = timezone.localdate()
        self.b = Branch.objects.create(name="Phone Bio")

    def _post(self, rows, url=None, name="Phone Bio"):
        data = {"name": name, "open_time": "09:00", "close_time": "22:00",
                "peak_account_code": "BSV003", "active": "on",
                "phone__id": [], "phone__phone_number": [], "phone__phone_type": [],
                "phone__start_date": [], "phone__end_date": []}
        for row in rows:
            for f in ("id", "phone_number", "phone_type", "start_date", "end_date"):
                data[f"phone__{f}"].append(str(row.get(f, "") or ""))
        return self.client.post(url or reverse("backoffice:branch_detail", args=[self.b.id]), data)

    def test_shop_and_wifi_rows_save_and_the_shop_phone_is_copied(self):
        r = self._post([
            {"phone_number": "02-111-1111", "phone_type": "Shop"},
            {"phone_number": "089-333-3333", "phone_type": "WiFi"},
            {"phone_number": "", "phone_type": "Shop"},  # added and left blank
        ])
        self.assertEqual(r.status_code, 302)
        rows = {p.phone_number: p.phone_type for p in BranchPhone.objects.filter(branch=self.b)}
        self.assertEqual(rows, {"02-111-1111": "Shop", "089-333-3333": "WiFi"})
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "02-111-1111")

    def test_a_new_number_ends_the_old_one_and_both_are_kept(self):
        old = BranchPhone.objects.create(branch=self.b, phone_number="081-111-1111",
                                         start_date=date(2025, 1, 1))
        r = self._post([
            {"id": old.pk, "phone_number": "081-111-1111", "phone_type": "Shop",
             "start_date": "2025-01-01", "end_date": (self.t - timedelta(days=1)).isoformat()},
            {"phone_number": "081-222-2222", "phone_type": "Shop", "start_date": self.t.isoformat()},
        ])
        self.assertEqual(r.status_code, 302)
        self.assertEqual(BranchPhone.objects.filter(branch=self.b).count(), 2)
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "081-222-2222")

    def test_a_branch_with_no_phone_history_keeps_its_phone_on_save(self):
        Branch.objects.filter(pk=self.b.pk).update(phone="02-444-4444")
        r = self._post([])
        self.assertEqual(r.status_code, 302)
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "02-444-4444")

    def test_a_wifi_number_alone_is_not_the_shop_phone(self):
        self._post([{"phone_number": "089-333-3333", "phone_type": "WiFi"}])
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "")

    def test_bad_rows_are_refused_and_nothing_saves(self):
        for row, message in (
            ({"phone_type": "Shop", "start_date": "2026-01-01"}, "the phone number is missing"),
            ({"phone_number": "0" * 40, "phone_type": "Shop"}, "longer than 32"),
            ({"phone_number": "0811111111", "phone_type": "Fax"}, "is not a phone type"),
            ({"phone_number": "0811111111", "phone_type": "Shop",
              "start_date": "2026-02-01", "end_date": "2026-01-01"}, "end date is before"),
        ):
            r = self._post([row])
            self.assertEqual(r.status_code, 200, message)
            self.assertIn(message, " ".join(r.context["form_errors"]))
        self.assertFalse(BranchPhone.objects.filter(branch=self.b).exists())

    def test_a_saved_number_cannot_be_emptied(self):
        old = BranchPhone.objects.create(branch=self.b, phone_number="081-111-1111")
        r = self._post([{"id": old.pk, "phone_number": "", "phone_type": "Shop"}])
        self.assertEqual(r.status_code, 200)
        self.assertIn("can't be emptied", " ".join(r.context["form_errors"]))

    def test_new_branch_saves_its_phone_rows(self):
        r = self._post([{"phone_number": "02-555-5555", "phone_type": "Shop"}],
                       url=reverse("backoffice:branch_new"), name="Phone New")
        self.assertEqual(r.status_code, 302)
        b = Branch.objects.get(name="Phone New")
        self.assertEqual(b.phone, "02-555-5555")
        self.assertEqual(b.phones.get().phone_number, "02-555-5555")

    def test_the_edit_page_shows_the_rows(self):
        BranchPhone.objects.create(branch=self.b, phone_number="089-333-3333", phone_type="WiFi")
        r = self.client.get(reverse("backoffice:branch_detail", args=[self.b.id]))
        self.assertContains(r, 'id="phones"')
        self.assertContains(r, "089-333-3333")
        self.assertContains(r, "Wi-Fi router SIM")

    def test_nightly_run_moves_to_a_number_on_its_start_date(self):
        BranchPhone.objects.create(branch=self.b, phone_number="081-111-1111",
                                   end_date=self.t - timedelta(days=1))
        BranchPhone.objects.create(branch=self.b, phone_number="081-222-2222", start_date=self.t)
        Branch.objects.filter(pk=self.b.pk).update(phone="081-111-1111")
        untouched = Branch.objects.create(name="Phone No History", phone="02-999-9999")
        out = StringIO()
        call_command("sync_branch_active", "--dry-run", stdout=out)
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "081-111-1111")
        call_command("sync_branch_active", stdout=out)
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "081-222-2222")
        self.assertIn("phone  Phone Bio: 081-222-2222", out.getvalue())
        untouched.refresh_from_db()
        self.assertEqual(untouched.phone, "02-999-9999")

    def test_migration_copies_each_branch_phone(self):
        import importlib
        from django.apps import apps
        migration = importlib.import_module("bravepos.migrations.0110_branch_phone")
        Branch.objects.create(name="Phone Old", phone=" 02-777-7777 ")
        Branch.objects.create(name="Phone Blank", phone="   ")
        migration.copy_current_phones(apps, None)
        self.assertEqual(
            list(BranchPhone.objects.filter(branch__name__startswith="Phone ")
                 .values_list("branch__name", "phone_number", "phone_type", "start_date")),
            [("Phone Old", "02-777-7777", "Shop", None)])

    def test_shop_settings_no_longer_sets_phone_or_logo(self):
        self.b.phone, self.b.logo_url = "02-111-1111", "https://old.example/logo.png"
        self.b.save()
        r = self.client.get(reverse("backoffice:shop_settings"), {"branch": str(self.b.id)})
        self.assertNotContains(r, 'name="logo_url"')
        self.assertNotContains(r, 'name="phone"')
        self.client.post(reverse("backoffice:shop_settings") + f"?branch={self.b.id}", {
            "shop_name": "The Rolling Pinn", "branch_name": "Phone Bio", "tax_id": "",
            "phone": "0999999999", "logo_url": "", "address_line_1": "", "address_line_2": "",
        })
        self.b.refresh_from_db()
        self.assertEqual(self.b.phone, "02-111-1111")
        self.assertEqual(self.b.logo_url, "https://old.example/logo.png")


class SyncBranchActiveTests(TestCase):
    """Nightly: a dated branch is active from its open date through its close
    date; an undated branch is left exactly as it is."""

    def setUp(self):
        self.t = timezone.localdate()
        d = timedelta(days=1)
        self.open_off = Branch.objects.create(name="S Open Off", active=False, open_date=self.t - d, close_date=self.t + d)
        self.opens_today = Branch.objects.create(name="S Opens Today", active=False, open_date=self.t)
        self.last_day = Branch.objects.create(name="S Last Day", active=True, open_date=self.t - 9 * d, close_date=self.t)
        self.closed_on = Branch.objects.create(name="S Closed On", active=True, open_date=self.t - 9 * d, close_date=self.t - d)
        self.upcoming_on = Branch.objects.create(name="S Upcoming On", active=True, open_date=self.t + d)
        self.undated_off = Branch.objects.create(name="S Undated Off", active=False)
        self.undated_on = Branch.objects.create(name="S Undated On", active=True, close_date=self.t - d)

    def _state(self):
        return {b.name: b.active for b in Branch.objects.filter(name__startswith="S ")}

    def test_dates_set_the_switch(self):
        out = StringIO()
        call_command("sync_branch_active", stdout=out)
        self.assertEqual(self._state(), {
            "S Open Off": True, "S Opens Today": True, "S Last Day": True,
            "S Closed On": False, "S Upcoming On": False,
            "S Undated Off": False, "S Undated On": True,
        })
        self.assertIn("2 switched on, 2 switched off", out.getvalue())

    def test_dry_run_writes_nothing_and_a_rerun_changes_nothing(self):
        before = self._state()
        call_command("sync_branch_active", "--dry-run", stdout=StringIO())
        self.assertEqual(self._state(), before)
        call_command("sync_branch_active", stdout=StringIO())
        out = StringIO()
        call_command("sync_branch_active", stdout=out)
        self.assertIn("0 switched on, 0 switched off", out.getvalue())


class UntickActiveWithDatesTests(_Admin):
    """Unticking "Branch active" while the dates cover today would be undone by
    the nightly switch, so the save is refused unless the dates go too."""

    def setUp(self):
        super().setUp()
        self.b = Branch.objects.create(name="Reg Bio", code="BIO")

    _form = BranchFormHistoryTests._form
    _post = BranchFormHistoryTests._post

    def _untick(self, **extra):
        data = self._form(**extra)
        del data["active"]
        return data

    def test_untick_with_dates_covering_today_is_refused(self):
        t = timezone.localdate()
        r = self._post(self._untick(open_date=str(t - timedelta(days=3)), close_date=str(t + timedelta(days=3))))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("switched back on tonight" in e for e in r.context["form_errors"]))
        self.b.refresh_from_db()
        self.assertTrue(self.b.active)

    def test_untick_with_no_close_date_is_refused_too(self):
        r = self._post(self._untick(open_date=str(timezone.localdate()), close_date=""))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(any("switched back on tonight" in e for e in r.context["form_errors"]))

    def test_proceed_anyway_clears_the_dates_and_saves_inactive(self):
        r = self._post(self._untick(open_date="", close_date=""))
        self.assertEqual(r.status_code, 302)
        self.b.refresh_from_db()
        self.assertFalse(self.b.active)
        self.assertIsNone(self.b.open_date)
        self.assertIsNone(self.b.close_date)

    def test_untick_outside_the_dates_saves(self):
        t = timezone.localdate()
        r = self._post(self._untick(open_date=str(t - timedelta(days=30)), close_date=str(t - timedelta(days=1))))
        self.assertEqual(r.status_code, 302)
        self.b.refresh_from_db()
        self.assertFalse(self.b.active)
        self.assertEqual(self.b.close_date, t - timedelta(days=1))

    def test_edit_page_carries_the_dialog(self):
        r = self.client.get(reverse("backoffice:branch_detail", args=[self.b.id]))
        self.assertContains(r, 'id="activeDlg"')
        self.assertContains(r, 'data-today="%s"' % timezone.localdate().isoformat())
        self.assertContains(r, "Proceed anyway")
