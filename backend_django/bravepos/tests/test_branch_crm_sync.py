"""BravePOS manages the branches; the CRM keeps a copy (bravepos.crm_branch_sync).

There is no CRM dropdown on the branch form any more.  Saving a branch sends
the CRM what it keeps:

* a new branch is created there and linked (``Branch.crm_branch_id``);
* an edit is sent only when the name or the active flag changed — a linked
  branch is updated, one not linked yet is created / linked at that point;
* the save never depends on the CRM: down or refusing, the branch is saved and
  the admin gets a warning.

The CRM client is mocked throughout — these tests make no network calls.

Run:
    python manage.py test bravepos.tests.test_branch_crm_sync \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import io
import os
from unittest import mock

import httpx
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, transaction
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from bravepos import crm, crm_branch_sync, loyalty
from bravepos.crm import CrmError
from bravepos.models import Branch, Settings, Staff


class CrmBranchIdConstraintTests(TestCase):
    """The database is the backstop: one CRM branch, one POS branch."""

    def test_two_branches_cannot_claim_one_crm_branch(self):
        Branch.objects.create(name="Paragon", crm_branch_id=1)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Branch.objects.create(name="Paragon 2", crm_branch_id=1)

    def test_any_number_of_branches_can_be_unlinked(self):
        Branch.objects.create(name="Paragon")
        Branch.objects.create(name="Khlong San")
        self.assertEqual(
            Branch.objects.filter(
                name__in=["Paragon", "Khlong San"], crm_branch_id=None).count(), 2)


class BranchSaveSyncsCrmTests(TestCase):
    """What saving the branch form sends to the CRM."""

    @classmethod
    def setUpTestData(cls):
        cls.password = "correct-horse-battery"
        cls.admin = Staff(
            name="CRM Admin", username="crmadmin",
            email="crmadmin@therollingpinn.com", role="admin",
            active=True, backoffice_access=True,
        )
        cls.admin.set_password(cls.password)
        cls.admin.save()
        Settings.objects.get_or_create(id="shop")
        cls.linked = Branch.objects.create(name="Khlong San", crm_branch_id=4)
        cls.unlinked = Branch.objects.create(name="Silom")

    def setUp(self):
        self.assertTrue(
            self.client.login(username="crmadmin", password=self.password))
        # No branch is in the loyalty rollout: syncing the branch copy does not
        # depend on it.
        rollout = mock.patch.dict(os.environ, {"CRM_BRANCHES": ""})
        configured = mock.patch("bravepos.crm.is_configured", return_value=True)
        create = mock.patch("bravepos.crm.create_branch", return_value=17)
        update = mock.patch("bravepos.crm.update_branch", return_value={"changed": []})
        for p in (rollout, configured, create, update):
            self.addCleanup(p.stop)
        rollout.start()
        configured.start()
        self.create = create.start()
        self.update = update.start()

    def _form(self, **overrides):
        data = {
            "name": "Siam Paragon", "code": "PGN", "tax_id": "", "pos_id": "",
            "address": "", "phone": "", "logo_url": "",
            "open_time": "10:00", "close_time": "22:00",
            "peak_account_code": "BSV003", "active": "on",
            "payment_mode": "test", "beam_merchant_id": "", "beam_api_key": "",
            "beam_card_fee_percent": "3.65", "omise_public_key": "",
            "omise_secret_key": "", "omise_fee_percent": "3.65",
        }
        data.update(overrides)
        return data

    def _edit(self, branch, follow=False, **overrides):
        overrides.setdefault("name", branch.name)
        return self.client.post(
            reverse("backoffice:branch_detail", args=[branch.id]),
            self._form(**overrides), follow=follow)

    # ── The form ────────────────────────────────────────────────────────
    def test_the_form_has_no_crm_dropdown(self):
        for url in (reverse("backoffice:branch_new"),
                    reverse("backoffice:branch_detail", args=[self.linked.id])):
            page = self.client.get(url)
            self.assertEqual(page.status_code, 200)
            self.assertNotContains(page, 'name="crm_branch"')
            self.assertNotContains(page, "CRM branch")
            self.assertNotContains(page, "None of the above")

    # ── A new branch ────────────────────────────────────────────────────
    def test_a_new_branch_is_created_in_the_crm_and_linked(self):
        response = self.client.post(reverse("backoffice:branch_new"), self._form())
        self.assertEqual(response.status_code, 302)
        b = Branch.objects.get(name="Siam Paragon")
        self.create.assert_called_once_with(
            "Siam Paragon", active=True, bravepos_branch_id=str(b.id))
        self.assertEqual(b.crm_branch_id, 17)
        self.update.assert_not_called()

    def test_a_new_inactive_branch_is_created_inactive(self):
        form = self._form()
        form.pop("active")
        self.client.post(reverse("backoffice:branch_new"), form)
        self.assertIs(self.create.call_args.kwargs["active"], False)

    def test_a_refused_new_branch_never_reaches_the_crm(self):
        response = self.client.post(reverse("backoffice:branch_new"),
                                    self._form(name="Khlong San"))  # duplicate name
        self.assertEqual(response.status_code, 200)
        self.create.assert_not_called()

    def test_a_crm_that_is_down_still_saves_the_new_branch(self):
        self.create.side_effect = CrmError("Couldn't reach the CRM (ConnectError).")
        response = self.client.post(reverse("backoffice:branch_new"), self._form(),
                                    follow=True)
        b = Branch.objects.get(name="Siam Paragon")
        self.assertIsNone(b.crm_branch_id)
        self.assertContains(response, "the CRM wasn&#x27;t updated")
        self.assertContains(response, "sync_crm_branches")

    def test_a_crm_id_another_branch_holds_is_not_linked_twice(self):
        self.create.return_value = 4  # already Khlong San's
        response = self.client.post(reverse("backoffice:branch_new"), self._form(),
                                    follow=True)
        self.assertIsNone(Branch.objects.get(name="Siam Paragon").crm_branch_id)
        self.assertEqual(Branch.objects.get(pk=self.linked.pk).crm_branch_id, 4)
        self.assertContains(response, "already linked")

    # ── Editing a linked branch ─────────────────────────────────────────
    def test_a_rename_is_sent(self):
        self._edit(self.linked, name="Khlong San (ICONSIAM)")
        self.update.assert_called_once_with(4, name="Khlong San (ICONSIAM)", active=None)
        self.create.assert_not_called()

    def test_switching_off_is_sent(self):
        form = self._form(name=self.linked.name)
        form.pop("active")
        self.client.post(reverse("backoffice:branch_detail", args=[self.linked.id]), form)
        self.update.assert_called_once_with(4, name=None, active=False)

    def test_any_other_change_sends_nothing(self):
        self._edit(self.linked, phone="02 000 0000", open_time="08:00")
        self.update.assert_not_called()
        self.create.assert_not_called()

    def test_a_crm_that_is_down_still_saves_the_edit(self):
        self.update.side_effect = CrmError("The CRM refused the request: HTTP 500")
        response = self._edit(self.linked, follow=True, name="Khlong San 2")
        self.assertEqual(Branch.objects.get(pk=self.linked.pk).name, "Khlong San 2")
        self.assertEqual(Branch.objects.get(pk=self.linked.pk).crm_branch_id, 4)
        self.assertContains(response, "the CRM wasn&#x27;t updated")

    # ── Editing a branch not linked yet ─────────────────────────────────
    def test_an_unlinked_branch_is_left_alone_unless_name_or_active_changes(self):
        self._edit(self.unlinked, phone="02 111 1111")
        self.create.assert_not_called()

    def test_renaming_an_unlinked_branch_creates_and_links_it(self):
        self._edit(self.unlinked, name="Silom Complex")
        self.create.assert_called_once_with(
            "Silom Complex", active=True, bravepos_branch_id=str(self.unlinked.id))
        self.assertEqual(Branch.objects.get(pk=self.unlinked.pk).crm_branch_id, 17)

    # ── Nothing configured ──────────────────────────────────────────────
    def test_no_crm_key_sends_nothing_and_saves_as_before(self):
        with mock.patch("bravepos.crm.is_configured", return_value=False):
            self.client.post(reverse("backoffice:branch_new"), self._form())
            self._edit(self.linked, name="Khlong San 3")
        self.assertTrue(Branch.objects.filter(name="Siam Paragon").exists())
        self.create.assert_not_called()
        self.update.assert_not_called()

    # ── Linking is not loyalty ──────────────────────────────────────────
    def test_a_linked_branch_outside_the_rollout_does_no_loyalty(self):
        self.client.post(reverse("backoffice:branch_new"), self._form())
        b = Branch.objects.get(name="Siam Paragon")
        self.assertEqual(b.crm_branch_id, 17)
        self.assertFalse(loyalty.enabled_for(b))


class TestsCannotReachTheLiveCrmTests(SimpleTestCase):
    """settings_test cuts the CRM off, whatever key the environment carries."""

    def test_no_key_and_an_address_that_never_resolves(self):
        self.assertFalse(crm.is_configured())
        self.assertEqual(crm._base_url(), "http://crm.invalid/api")

    def test_a_new_branch_is_not_sent_anywhere(self):
        with mock.patch("httpx.request") as req:
            self.assertEqual(crm_branch_sync.after_save(
                Branch(name="Brand New"), created=True), "")
        req.assert_not_called()


class CrmBranchClientTests(SimpleTestCase):
    """What the client puts on the wire."""

    def _reply(self, body, status=200):
        return httpx.Response(status, json=body)

    def setUp(self):
        env = mock.patch.dict(os.environ, {"CRM_API_KEY": "k"})
        self.addCleanup(env.stop)
        env.start()

    def test_create_sends_name_active_and_the_bravepos_id(self):
        with mock.patch("httpx.request",
                        return_value=self._reply({"ok": True, "branch_id": 9})) as req:
            self.assertEqual(crm.create_branch(" Paragon ", active=False,
                                               bravepos_branch_id="abc"), 9)
        method, url = req.call_args.args
        self.assertEqual((method, url.endswith("/branches/")), ("POST", True))
        self.assertEqual(req.call_args.kwargs["json"],
                         {"name": "Paragon", "active": False, "bravepos_branch_id": "abc"})

    def test_update_sends_only_what_is_given(self):
        with mock.patch("httpx.request",
                        return_value=self._reply({"ok": True, "changed": ["name"]})) as req:
            crm.update_branch(4, name="Paragon")
        method, url = req.call_args.args
        self.assertEqual(method, "PATCH")
        self.assertTrue(url.endswith("/branches/4/"))
        self.assertEqual(req.call_args.kwargs["json"], {"name": "Paragon"})

    def test_update_with_nothing_to_send_makes_no_call(self):
        with mock.patch("httpx.request") as req:
            crm.update_branch(4)
        req.assert_not_called()

    def test_a_refusal_is_a_crm_error(self):
        with mock.patch("httpx.request", return_value=self._reply(
                {"ok": False, "error": "Only name and active can be changed"}, 400)):
            with self.assertRaises(CrmError):
                crm.update_branch(4, active=True)


class SyncCrmBranchesCommandTests(TestCase):
    """``manage.py sync_crm_branches``: the repair for a save the CRM missed."""

    @classmethod
    def setUpTestData(cls):
        Branch.objects.create(name="Khlong San", crm_branch_id=4, active=True)
        Branch.objects.create(name="Paragon", crm_branch_id=1, active=False)
        Branch.objects.create(name="Not linked")

    def setUp(self):
        configured = mock.patch("bravepos.crm.is_configured", return_value=True)
        listing = mock.patch("bravepos.crm.list_branches", return_value=[
            {"id": 4, "name": "Khlong San", "active": True},
            {"id": 1, "name": "The Rolling Pinn - Siam Paragon", "active": True},
            {"id": 13, "name": "Shop Online", "active": True},
        ])
        update = mock.patch("bravepos.crm.update_branch", return_value={"changed": []})
        for p in (configured, listing, update):
            self.addCleanup(p.stop)
        configured.start()
        listing.start()
        self.update = update.start()

    def _run(self, *args):
        out = io.StringIO()
        call_command("sync_crm_branches", *args, stdout=out)
        return out.getvalue()

    def test_report_only_by_default(self):
        out = self._run()
        self.assertIn("DIFFERS  Paragon (CRM #1)", out)
        self.assertNotIn("Khlong San (CRM", out)
        unlinked = Branch.objects.filter(crm_branch_id=None).count()
        self.assertIn(f"{unlinked} BravePOS branch(es) not linked", out)
        self.assertIn("1 CRM branch(es) not linked to BravePOS", out)
        self.update.assert_not_called()

    def test_apply_sends_only_the_differences(self):
        out = self._run("--apply")
        self.update.assert_called_once_with(1, name="Paragon", active=False)
        self.assertIn("UPDATED  Paragon", out)

    def test_a_failed_update_fails_the_command(self):
        self.update.side_effect = CrmError("down")
        with self.assertRaises(CommandError):
            self._run("--apply")

    def test_no_key_is_an_error(self):
        with mock.patch("bravepos.crm.is_configured", return_value=False):
            with self.assertRaises(CommandError):
                self._run()


class NightlyDateSwitchSyncsCrmTests(TestCase):
    """``sync_branch_active`` switches a linked branch's CRM copy as well."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()
        day = timedelta(days=1)
        # Closed yesterday but still on: the job switches both off.
        self.linked = Branch.objects.create(
            name="N Linked", active=True, crm_branch_id=21,
            open_date=today - 9 * day, close_date=today - day)
        self.unlinked = Branch.objects.create(
            name="N Unlinked", active=True,
            open_date=today - 9 * day, close_date=today - day)
        # Already right: the job leaves it, and so does the CRM push.
        self.steady = Branch.objects.create(
            name="N Steady", active=True, crm_branch_id=22, open_date=today - 9 * day)
        configured = mock.patch("bravepos.crm.is_configured", return_value=True)
        update = mock.patch("bravepos.crm.update_branch", return_value={"changed": ["active"]})
        for p in (configured, update):
            self.addCleanup(p.stop)
        configured.start()
        self.update = update.start()

    def _run(self, *args):
        out = io.StringIO()
        call_command("sync_branch_active", *args, stdout=out)
        return out.getvalue()

    def test_a_linked_branch_is_switched_in_the_crm_too(self):
        out = self._run()
        self.update.assert_called_once_with(21, active=False)
        self.assertFalse(Branch.objects.get(pk=self.unlinked.pk).active)
        self.assertIn("CRM: 1 switched, 0 failed", out)

    def test_a_dry_run_sends_nothing(self):
        self._run("--dry-run")
        self.update.assert_not_called()

    def test_a_crm_that_is_down_does_not_undo_the_switch(self):
        self.update.side_effect = CrmError("Couldn't reach the CRM (ConnectError).")
        out = self._run()
        self.assertFalse(Branch.objects.get(pk=self.linked.pk).active)
        self.assertIn("CRM failed  N Linked", out)
        self.assertIn("sync_crm_branches --apply", out)

    def test_no_crm_key_sends_nothing(self):
        with mock.patch("bravepos.crm.is_configured", return_value=False):
            out = self._run()
        self.update.assert_not_called()
        self.assertNotIn("CRM:", out)
        self.assertFalse(Branch.objects.get(pk=self.linked.pk).active)
