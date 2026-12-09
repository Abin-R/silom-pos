"""A PIN reset has to get the staff member off the till as well.

A staff account holds one till session at a time: `auth_pin_login` refuses a
second login with "already signed in at X". That rule is right while the
tablet is in someone's hands and wrong the moment it is not — a till that
went flat, crashed, dropped off the network or went away for repair keeps the
row, and the account is locked out of every other device.

Resetting the PIN is what an admin reaches for when someone says they cannot
get in, so it is the reset that has to clear the session. On its own it fixes
nothing: the new PIN is refused everywhere else for exactly the same reason
the old one was.

Run:
    python manage.py test bravepos.tests.test_till_session_logout \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from datetime import timedelta

from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from bravepos.models import AuditLog, Branch, BranchSession, Staff


class PinResetMixin:
    """One branch, two cashiers, either of whom may be holding a till."""

    @classmethod
    def build(cls):
        cls.password = "correct-horse-battery"
        cls.admin = Staff(
            name="Backoffice Admin", username="boss",
            email="boss@therollingpinn.com", role="admin",
            active=True, backoffice_access=True,
        )
        cls.admin.set_password(cls.password)
        cls.admin.save()

        cls.branch = Branch.objects.create(name="Siam Paragon (Mooncake)", code="SPM")
        cls.other_branch = Branch.objects.create(name="The Mall Bangkae")

        cls.cashier = Staff.objects.create(
            name="Cashier", email="cashier@tills.invalid", role="cashier",
        )
        cls.cashier.set_pin("0000")
        cls.cashier.save()
        cls.cashier.branches.add(cls.branch, cls.other_branch)

        cls.colleague = Staff.objects.create(
            name="Da", email="da@tills.invalid", role="cashier",
        )
        cls.colleague.set_pin("1111")
        cls.colleague.save()
        cls.colleague.branches.add(cls.branch)

    def sign_in_on_a_till(self, member, branch=None):
        return BranchSession.objects.create(
            branch=branch or self.branch, staff=member,
            token=BranchSession.new_token(),
        )

    def form_url(self, member):
        return reverse("backoffice:staff_detail", args=[member.id])

    def pin_login(self, member, pin, branch):
        return Client().post(
            "/api/auth/pin-login",
            {"staff_id": str(member.id), "pin": pin, "branch_id": str(branch.id)},
            content_type="application/json",
        )


class PinResetEndsTheSessionTests(PinResetMixin, TestCase):

    @classmethod
    def setUpTestData(cls):
        cls.build()

    def setUp(self):
        self.assertTrue(self.client.login(username="boss", password=self.password))

    def edit(self, member, **fields):
        data = {"name": member.name, "role": member.role, "pin": "", "active": "on"}
        data.update(fields)
        return self.client.post(self.form_url(member), data)

    def test_the_new_pin_works_on_a_different_device(self):
        """The whole point. Without the session going too, the reset hands
        someone a PIN that is refused everywhere, for the same reason the old
        one was."""
        self.sign_in_on_a_till(self.cashier)

        blocked = self.pin_login(self.cashier, "0000", self.other_branch)
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json().get("code"), "user_already_signed_in")

        self.edit(self.cashier, pin="4321")

        allowed = self.pin_login(self.cashier, "4321", self.other_branch)
        self.assertEqual(allowed.status_code, 200, allowed.content)
        self.assertTrue(allowed.json().get("token"))

    def test_the_old_tablets_token_stops_working(self):
        """Nothing can be pushed to a tablet that is off or out of range, so
        the token going dead on its next call is the whole mechanism."""
        session = self.sign_in_on_a_till(self.cashier)
        till = Client(HTTP_AUTHORIZATION=f"Bearer {session.token}")
        self.assertEqual(till.get("/api/auth/me").status_code, 200)

        self.edit(self.cashier, pin="4321")

        self.assertEqual(till.get("/api/auth/me").status_code, 401)

    def test_it_does_not_touch_a_colleague(self):
        self.sign_in_on_a_till(self.cashier)
        self.sign_in_on_a_till(self.colleague)

        self.edit(self.cashier, pin="4321")

        self.assertFalse(BranchSession.objects.filter(staff=self.cashier).exists())
        self.assertTrue(
            BranchSession.objects.filter(staff=self.colleague).exists(),
            "Da was signed out of a till she had nothing to do with",
        )

    def test_saving_without_changing_the_pin_leaves_them_signed_in(self):
        """Renaming somebody, or flipping a role, must not empty their till."""
        self.sign_in_on_a_till(self.cashier)
        self.edit(self.cashier, name="Cashier 1")

        self.cashier.refresh_from_db()
        self.assertEqual(self.cashier.name, "Cashier 1")
        self.assertTrue(
            BranchSession.objects.filter(staff=self.cashier).exists(),
            "a rename signed the cashier out mid-sale",
        )

    def test_a_refused_pin_changes_nothing_at_all(self):
        """A 5-digit PIN is rejected — it can never be typed on the pad. The
        session must survive it, or a typo empties the till *and* leaves the
        old PIN in place."""
        self.sign_in_on_a_till(self.cashier)
        self.edit(self.cashier, pin="12345")

        self.cashier.refresh_from_db()
        self.assertTrue(self.cashier.check_pin("0000"))
        self.assertTrue(BranchSession.objects.filter(staff=self.cashier).exists())

    def test_merely_opening_the_form_signs_nobody_out(self):
        self.sign_in_on_a_till(self.cashier)
        self.assertEqual(self.client.get(self.form_url(self.cashier)).status_code, 200)
        self.assertTrue(BranchSession.objects.filter(staff=self.cashier).exists())

    def test_it_needs_a_backoffice_login(self):
        self.sign_in_on_a_till(self.cashier)
        Client().post(self.form_url(self.cashier),
                      {"name": "Cashier", "role": "cashier", "pin": "4321",
                       "active": "on"})
        self.assertTrue(BranchSession.objects.filter(staff=self.cashier).exists())
        self.cashier.refresh_from_db()
        self.assertTrue(self.cashier.check_pin("0000"))

    def test_the_audit_log_names_who_did_it_and_where(self):
        self.sign_in_on_a_till(self.cashier)
        self.edit(self.cashier, pin="4321")

        entry = AuditLog.objects.filter(action="logout", model="BranchSession").first()
        self.assertIsNotNone(entry, "the session was ended with no trace")
        self.assertEqual(entry.actor_label, "Backoffice Admin")
        self.assertIn("Cashier", entry.object_label)
        self.assertIn(self.branch.name, entry.object_label)
        self.assertEqual(entry.note, "till PIN reset")

    def test_a_staff_member_on_no_till_resets_fine(self):
        self.edit(self.cashier, pin="4321")
        self.cashier.refresh_from_db()
        self.assertTrue(self.cashier.check_pin("4321"))



class OneTabletPerAccountTests(PinResetMixin, TestCase):
    """An account is signed in on one tablet at a time — a second tablet is
    refused. But a till's logout is fire-and-forget: when it fails (wifi
    still waking, tablet offline) the app forgets its token while the row
    stays, so the *same* tablet must be able to sign straight back in."""

    @classmethod
    def setUpTestData(cls):
        cls.build()

    def login(self, member, pin, branch, device_id):
        return Client().post(
            "/api/auth/pin-login",
            {"staff_id": str(member.id), "pin": pin,
             "branch_id": str(branch.id), "device_id": device_id},
            content_type="application/json",
        )

    def test_another_tablet_is_refused(self):
        first = self.login(self.cashier, "0000", self.branch, "tablet-a")
        self.assertEqual(first.status_code, 200, first.content)

        second = self.login(self.cashier, "0000", self.branch, "tablet-b")

        self.assertEqual(second.status_code, 409)
        self.assertEqual(second.json().get("code"), "user_already_signed_in")
        self.assertIn(self.branch.name, second.json()["detail"])
        till = Client(HTTP_AUTHORIZATION=f"Bearer {first.json()['token']}")
        self.assertEqual(till.get("/api/auth/me").status_code, 200,
                         "the refused login knocked the first tablet off")

    def test_another_branch_is_refused_too(self):
        self.login(self.cashier, "0000", self.branch, "tablet-a")
        res = self.login(self.cashier, "0000", self.other_branch, "tablet-b")
        self.assertEqual(res.status_code, 409)

    def test_the_same_tablet_reclaims_a_session_it_failed_to_log_out_of(self):
        """The screenshots: same till, same branch, "already signed in at"
        its own branch."""
        old = self.login(self.cashier, "0000", self.branch, "tablet-a").json()

        again = self.login(self.cashier, "0000", self.branch, "tablet-a")

        self.assertEqual(again.status_code, 200, again.content)
        self.assertEqual(BranchSession.objects.filter(staff=self.cashier).count(), 1)
        till = Client(HTTP_AUTHORIZATION=f"Bearer {old['token']}")
        self.assertEqual(till.get("/api/auth/me").status_code, 401)

    def test_a_login_without_a_device_id_is_refused_like_before(self):
        """Apps from before device ids can't prove they are the same tablet."""
        self.login(self.cashier, "0000", self.branch, "tablet-a")
        res = self.pin_login(self.cashier, "0000", self.branch)
        self.assertEqual(res.status_code, 409)

    def test_a_blank_device_id_does_not_match_an_old_blank_session(self):
        self.sign_in_on_a_till(self.cashier)  # pre-device-id row
        res = self.login(self.cashier, "0000", self.branch, "")
        self.assertEqual(res.status_code, 409)

    def test_a_wrong_pin_leaves_the_session_alone(self):
        self.login(self.cashier, "0000", self.branch, "tablet-a")
        res = self.login(self.cashier, "9999", self.branch, "tablet-a")
        self.assertEqual(res.status_code, 401)
        self.assertEqual(BranchSession.objects.filter(staff=self.cashier).count(), 1)

    def go_quiet(self, token, minutes):
        BranchSession.objects.filter(token=token).update(
            last_seen_at=timezone.now() - timedelta(minutes=minutes),
        )

    def test_a_reinstalled_app_takes_over_a_silent_session(self):
        """Uninstalling wipes the device id, so the reinstalled app sends a
        new one. Once the old install has gone quiet, its session is free."""
        old = self.login(self.cashier, "0000", self.branch, "old-install").json()
        self.go_quiet(old["token"], 6)

        res = self.login(self.cashier, "0000", self.branch, "new-install")

        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(
            list(BranchSession.objects.filter(staff=self.cashier)
                 .values_list("device_id", flat=True)),
            ["new-install"],
        )
        till = Client(HTTP_AUTHORIZATION=f"Bearer {old['token']}")
        self.assertEqual(till.get("/api/auth/me").status_code, 401)
        entry = AuditLog.objects.filter(
            model="BranchSession", action="logout",
        ).latest("at")
        self.assertIn("silent since", entry.note)
        self.assertIn(self.branch.name, entry.object_label)

    def test_a_silent_session_at_another_branch_is_freed_too(self):
        old = self.login(self.cashier, "0000", self.branch, "tablet-a").json()
        self.go_quiet(old["token"], 30)
        res = self.login(self.cashier, "0000", self.other_branch, "tablet-b")
        self.assertEqual(res.status_code, 200, res.content)

    def test_a_till_still_in_use_is_not_taken_over(self):
        old = self.login(self.cashier, "0000", self.branch, "tablet-a").json()
        self.go_quiet(old["token"], 2)

        res = self.login(self.cashier, "0000", self.branch, "tablet-b")

        self.assertEqual(res.status_code, 409)
        self.assertIn("try again in 3 min", res.json()["detail"])
        till = Client(HTTP_AUTHORIZATION=f"Bearer {old['token']}")
        self.assertEqual(till.get("/api/auth/me").status_code, 200)

    def test_a_wrong_pin_does_not_free_a_silent_session(self):
        old = self.login(self.cashier, "0000", self.branch, "tablet-a").json()
        self.go_quiet(old["token"], 30)
        res = self.login(self.cashier, "9999", self.branch, "tablet-b")
        self.assertEqual(res.status_code, 401)
        self.assertTrue(BranchSession.objects.filter(token=old["token"]).exists())

    def test_a_colleague_on_the_same_tablet_is_untouched(self):
        self.login(self.colleague, "1111", self.branch, "tablet-a")
        self.login(self.cashier, "0000", self.branch, "tablet-a")
        self.assertTrue(BranchSession.objects.filter(staff=self.colleague).exists())
