"""Overdue periodic stock check alerts (Retail Audit Alerts).

Run:
    python manage.py test bravepos.tests.test_periodic_check_alerts \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from bravepos import periodic_check_alerts as alerts
from bravepos.models import Branch, PeriodicCheckWatch, PeriodicStockCheck
from bravepos.tests.test_user_management_and_audit import make_user, sign_in

from .factories import make_branch, make_order, make_product

TODAY = date(2026, 12, 20)
MADE = set()


def checked(branch, on, by="Nok"):
    row = PeriodicStockCheck.objects.create(branch=branch, created_by=by, counted=3)
    at = timezone.make_aware(datetime.combine(on, time(15, 0)))
    PeriodicStockCheck.objects.filter(pk=row.pk).update(created_at=at)


def sold(branch, on, status="completed"):
    make_order(branch, [], status=status,
               created_at=timezone.make_aware(datetime.combine(on, time(12, 0))))


def branch(name, region="", trading=True, **register):
    # Migrations seed a branch of their own; only the ones made here count.
    Branch.objects.exclude(name__in=MADE).update(active=False)
    MADE.add(name)
    b = make_branch(name=name)
    b.region = region
    register.setdefault("open_date", date(2024, 1, 1))  # Active in the register
    for k, v in register.items():
        setattr(b, k, v)
    b.save()
    if trading:
        sold(b, TODAY)  # inside every period the tests look at
    return b


def late_names(today=TODAY):
    return [b.name for b, _w, _l, _d in alerts.late_branches(today)]


class DeadlineTests(TestCase):
    def setUp(self):
        self.bkk = branch("Siam Paragon", "BKK")
        self.up = branch("Central Ayutthaya", "Upcountry")
        self.blank = branch("Pop-up Siam")  # no region yet → 30 days
        # Watching since long ago, so only the checks below decide.
        for b in (self.bkk, self.up, self.blank):
            PeriodicCheckWatch.objects.create(branch=b, since=date(2026, 1, 1))

    def test_bkk_is_due_every_7_days(self):
        checked(self.bkk, TODAY - timedelta(days=7))
        checked(self.up, TODAY)
        checked(self.blank, TODAY)
        self.assertEqual(late_names(), [])          # due today: not late yet
        self.assertEqual(late_names(TODAY + timedelta(days=1)), ["Siam Paragon"])

    def test_other_regions_every_30_days(self):
        checked(self.bkk, TODAY)
        checked(self.up, TODAY - timedelta(days=30))
        checked(self.blank, TODAY - timedelta(days=31))
        self.assertEqual(late_names(), ["Pop-up Siam"])
        self.assertEqual(late_names(TODAY + timedelta(days=1)), ["Central Ayutthaya", "Pop-up Siam"])

    def test_the_latest_check_counts(self):
        checked(self.bkk, TODAY - timedelta(days=40))
        checked(self.bkk, TODAY - timedelta(days=2))
        checked(self.up, TODAY)
        checked(self.blank, TODAY)
        self.assertEqual(late_names(), [])

    def test_a_test_branch_is_not_watched(self):
        branch("test branch (TH)", "BKK", is_test=True)
        PeriodicCheckWatch.objects.update(since=date(2026, 1, 1))
        for b in (self.bkk, self.up, self.blank):
            checked(b, TODAY)
        self.assertEqual(late_names(TODAY + timedelta(days=400)),
                         ["Central Ayutthaya", "Pop-up Siam", "Siam Paragon"])
        self.assertFalse(PeriodicCheckWatch.objects.filter(branch__name="test branch (TH)").exists())


class CsBranchTests(TestCase):
    """The CS team branch takes orders but keeps no shelf: stock checks do not
    apply to it (owner, 2026-12-09)."""

    def test_a_cs_branch_is_not_watched(self):
        shop = branch("Siam Paragon", "BKK")
        cs = branch("BIO HOUSE CS Team", "BKK", is_cs=True)
        # Both watched since long ago and never checked: only the shop is late.
        for b in (shop, cs):
            PeriodicCheckWatch.objects.create(branch=b, since=date(2026, 1, 1))
        self.assertEqual(late_names(TODAY + timedelta(days=400)), [shop.name])


class NoSalesTests(TestCase):
    """A shop that took no order since its clock started is not reported."""

    def setUp(self):
        self.shop = branch("Siam Paragon", "BKK", trading=False)
        PeriodicCheckWatch.objects.create(branch=self.shop, since=date(2026, 1, 1))
        checked(self.shop, TODAY - timedelta(days=10))      # due 17/12, late on 20/12

    def test_no_order_at_all(self):
        self.assertEqual(late_names(), [])

    def test_only_orders_before_the_last_check(self):
        sold(self.shop, TODAY - timedelta(days=11))
        self.assertEqual(late_names(), [])

    def test_cancelled_orders_do_not_count(self):
        sold(self.shop, TODAY - timedelta(days=3), status="cancel")
        self.assertEqual(late_names(), [])

    def test_one_order_since_the_check_counts(self):
        sold(self.shop, TODAY - timedelta(days=10))          # the day of the check
        self.assertEqual(late_names(), ["Siam Paragon"])


class BranchFormTests(TestCase):
    def test_the_test_branch_tick_saves(self):
        from backoffice.views import _apply_branch_form
        b = make_branch(name="Pop-up Siam")
        _apply_branch_form(b, {"name": "Pop-up Siam", "active": "on", "is_test": "on"})
        self.assertTrue(b.is_test)
        _apply_branch_form(b, {"name": "Pop-up Siam", "active": "on"})
        self.assertFalse(b.is_test)


class WatchTests(TestCase):
    def test_a_branch_never_checked_is_measured_from_first_sight(self):
        b = branch("Siam Paragon", "BKK")
        self.assertEqual(late_names(), [])  # first run: the clock starts today
        self.assertEqual(PeriodicCheckWatch.objects.get(branch=b).since, TODAY)
        self.assertEqual(late_names(TODAY + timedelta(days=7)), [])
        self.assertEqual(late_names(TODAY + timedelta(days=8)), ["Siam Paragon"])

    def test_only_active_branches_are_watched(self):
        branch("Old Shop", "BKK", open_date=date(2024, 1, 1), close_date=TODAY - timedelta(days=1))
        branch("New Shop", "BKK", open_date=TODAY + timedelta(days=5))
        branch("Off", "BKK", active=False)
        branch("No Dates", "BKK", open_date=None)          # not Active in the register
        branch("Closes Today", "BKK", close_date=TODAY)     # still Active today
        branch("Open Shop", "BKK", open_date=date(2024, 1, 1))
        PeriodicCheckWatch.objects.update(since=date(2026, 1, 1))
        alerts.late_branches(TODAY)
        PeriodicCheckWatch.objects.update(since=date(2026, 1, 1))
        self.assertEqual(late_names(), ["Closes Today", "Open Shop"])


@mock.patch("bravepos.seatalk.send_group_text", return_value=True)
class RunTests(TestCase):
    def setUp(self):
        self.bkk = branch("Siam Paragon", "BKK")
        self.up = branch("Central Ayutthaya", "Upcountry")
        for b in (self.bkk, self.up):
            PeriodicCheckWatch.objects.create(branch=b, since=date(2026, 1, 1))
        checked(self.bkk, date(2026, 12, 10), by="Nok")
        checked(self.up, TODAY)

    def test_posts_one_message_naming_each_late_branch(self, send):
        with mock.patch.dict("os.environ", {"SEATALK_DISCOUNT_GROUP_ID": "RETAIL"}):
            text, sent = alerts.run(TODAY)
        self.assertTrue(sent)
        send.assert_called_once_with("RETAIL", text)
        self.assertIn("BravePOS: periodic stock check overdue", text)
        self.assertIn("• Siam Paragon (BKK) — last check 10/12/2026 by Nok, 10 days ago; was due 17/12/2026", text)
        self.assertNotIn("Central Ayutthaya", text)
        self.assertIn(reverse("backoffice:periodic_check"), text)

    def test_each_missed_deadline_is_reported_once(self, send):
        alerts.run(TODAY)
        self.assertEqual(alerts.run(TODAY), (None, False))
        for days in range(1, 20):
            self.assertEqual(alerts.run(TODAY + timedelta(days=days)), (None, False))
        self.assertEqual(send.call_count, 1)

    def test_a_branch_late_again_after_its_next_check_is_reported_again(self, send):
        alerts.run(TODAY)                                   # missed 17/12
        checked(self.bkk, TODAY + timedelta(days=2))        # 22/12 → due 29/12
        checked(self.up, TODAY + timedelta(days=2))
        sold(self.bkk, TODAY + timedelta(days=5))
        self.assertEqual(alerts.run(TODAY + timedelta(days=9)), (None, False))   # 29/12
        text, _sent = alerts.run(TODAY + timedelta(days=10))                      # 30/12
        self.assertIn("Siam Paragon", text)
        self.assertEqual(send.call_count, 2)

    def test_a_new_late_branch_is_reported_without_repeating_the_old_one(self, send):
        alerts.run(TODAY)
        text, _sent = alerts.run(date(2027, 1, 20))     # Ayutthaya due 19/01
        self.assertIn("Central Ayutthaya", text)
        self.assertNotIn("Siam Paragon", text)

    def test_stops_once_the_branch_counts(self, send):
        alerts.run(TODAY)
        checked(self.bkk, TODAY + timedelta(days=1))
        self.assertEqual(alerts.run(TODAY + timedelta(days=1)), (None, False))
        self.assertEqual(send.call_count, 1)

    def test_a_failed_post_is_tried_again(self, send):
        send.return_value = False
        alerts.run(TODAY)
        send.return_value = True
        alerts.run(TODAY)
        self.assertEqual(send.call_count, 2)

    def test_command_dry_run_posts_nothing(self, send):
        out = StringIO()
        with mock.patch("django.utils.timezone.localdate", return_value=TODAY):
            call_command("periodic_check_alerts", "--dry-run", stdout=out)
        self.assertIn("Siam Paragon", out.getvalue())
        self.assertIn("dry run: not posted", out.getvalue())
        send.assert_not_called()
        self.assertIsNone(PeriodicCheckWatch.objects.get(branch=self.bkk).last_alerted_on)


class PageRecordsTheCheckTests(TestCase):
    def test_every_save_is_recorded_even_when_nothing_moved(self):
        b = branch("Siam Paragon", "BKK")
        p = make_product(b, name="Egg Tart", stock=6)
        sign_in(self.client, make_user(username="bo", email="bo@example.com", role="admin"))
        self.client.post(reverse("backoffice:periodic_check") + f"?branch={b.id}",
                         {"product_id": [str(p.id)], "seen": ["6"], "count": ["6"]})
        row = PeriodicStockCheck.objects.get(branch=b)
        self.assertEqual((row.counted, row.stock_in, row.stock_out), (1, None, None))
