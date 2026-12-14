"""Backoffice: change your own password (user menu → Change password).

Run:
    python manage.py test bravepos.tests.test_change_password \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from django.test import Client, TestCase
from django.urls import reverse

from bravepos.models import AuditLog, Staff
from bravepos.tests.test_user_management_and_audit import PASSWORD, make_user, sign_in

NEW = "a-brand-new-passphrase"
URL = reverse("backoffice:change_password")


def can_sign_in(staff, password):
    return Client().post(reverse("backoffice:login"), {
        "username": staff.username, "password": password}).status_code == 302


class ChangePasswordTests(TestCase):
    def setUp(self):
        self.me = make_user(username="nok", email="nok@example.com", role="cashier")
        sign_in(self.client, self.me)

    def change(self, current=PASSWORD, new=NEW, again=None, client=None):
        return (client or self.client).post(URL, {
            "current_password": current, "new_password": new,
            "new_password2": NEW if again is None else again})

    def test_change_keeps_this_browser_signed_in(self):
        res = self.change()
        self.assertRedirects(res, URL, fetch_redirect_response=False)
        self.assertContains(self.client.get(URL), "Password changed.")
        self.assertEqual(self.client.get(reverse("backoffice:dashboard")).status_code, 200)
        self.assertFalse(can_sign_in(self.me, PASSWORD))
        self.assertTrue(can_sign_in(self.me, NEW))

    def test_other_browsers_are_signed_out(self):
        phone = Client()
        sign_in(phone, self.me)
        self.assertEqual(phone.get(reverse("backoffice:dashboard")).status_code, 200)
        self.change()
        res = phone.get(reverse("backoffice:dashboard"))
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("backoffice:login"), res["Location"])

    def test_refusals_leave_the_password_alone(self):
        before = Staff.objects.get(pk=self.me.pk).password_hash
        for kwargs, msg in (
            ({"current": "not-my-password"}, "Your current password is not right."),
            ({"new": "short", "again": "short"}, "at least 10 characters"),
            ({"again": "something-else-entirely"}, "The two new passwords are not the same."),
            ({"new": PASSWORD, "again": PASSWORD}, "same as your current one"),
        ):
            with self.subTest(msg=msg):
                res = self.change(**kwargs)
                self.assertEqual(res.status_code, 200)
                self.assertContains(res, msg)
                # Nothing typed comes back in the page.
                self.assertNotContains(res, PASSWORD)
        self.assertEqual(Staff.objects.get(pk=self.me.pk).password_hash, before)
        self.assertTrue(can_sign_in(self.me, PASSWORD))

    def test_signed_out_goes_to_sign_in(self):
        res = Client().get(URL)
        self.assertEqual(res.status_code, 302)
        self.assertIn(reverse("backoffice:login"), res["Location"])

    def test_link_in_the_user_menu(self):
        self.assertContains(self.client.get(reverse("backoffice:dashboard")), f'href="{URL}"')

    def test_audit_log_records_it_without_the_password(self):
        self.change()
        rows = AuditLog.objects.filter(model="Staff", object_id=str(self.me.pk), action="update")
        row = rows.get(note="changed own password")
        self.assertEqual(row.actor_id, self.me.pk)
        for row in rows:
            self.assertNotIn(NEW, str(row.changes))
            self.assertNotIn(self.me.password_hash[:20], str(row.changes))


class EveryRoleTests(TestCase):
    """Limited roles keep their allowlists but can all change their password."""

    def test_limited_roles(self):
        for role in ("viewer", "packer", "logistic", "stock_supervisor", "cs"):
            with self.subTest(role=role):
                client = Client()
                staff = make_user(username=role, email=f"{role}@example.com", role=role)
                sign_in(client, staff)
                self.assertEqual(client.get(URL).status_code, 200)
                res = client.post(URL, {"current_password": PASSWORD,
                                        "new_password": NEW, "new_password2": NEW})
                self.assertRedirects(res, URL, fetch_redirect_response=False)
                self.assertTrue(can_sign_in(staff, NEW))
                # Still kept to its own pages.
                self.assertEqual(client.get(reverse("backoffice:user_list")).status_code, 403)
