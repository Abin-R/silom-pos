"""Retail branches: Beam payments are filed to Accounts Receivable – BEAM
(113115), everything else to the branch's own account, as before.

Run:
    python manage.py test bravepos.tests.test_peak_beam_receivable --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import os
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.core.management import call_command

from bravepos.peak import retail_payment_account

from .test_consolidation_reissue import CONTACT_ID, ConsolidationTestCase, FakePeak


class BeamReceivableTests(ConsolidationTestCase):
    def issue(self):
        fake = FakePeak()
        with fake.patch(), mock.patch.dict(os.environ, {"PEAK_BRAVEPOS_CONTACT_ID": CONTACT_ID}):
            call_command("consolidate_daily", "--issue", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(len(fake.enqueued), 1)
        return fake.enqueued[0]["paidPayments"]["payments"]

    def bill(self, number, method, total="160.00"):
        order = self.make_order(self.today - timedelta(days=1), number, total=total)
        type(order).objects.filter(pk=order.pk).update(payment_method=method)

    def test_beam_and_its_wallets_go_to_the_beam_receivable(self):
        self.bill("PS1", "Beam QR")
        self.bill("PS2", "Beam KPlus")
        self.bill("PS3", "Cash")
        self.bill("PS4", "Custom · EDC Kbank")
        payments = self.issue()
        self.assertEqual([{k: v for k, v in p.items() if k != "paymentMethod"} for p in payments],
                         [{"accountCode": "113115", "amount": 320.0},
                          {"code": "BSV003", "amount": 320.0}])

    def test_a_day_without_beam_files_exactly_as_before(self):
        self.bill("PS1", "Cash")
        payments = self.issue()
        self.assertEqual(len(payments), 1)
        self.assertEqual((payments[0]["code"], payments[0]["amount"]), ("BSV003", 160.0))

    def test_a_branch_with_its_own_account_keeps_it_for_non_beam(self):
        self.branch.peak_account_code = "113105"
        self.branch.save()
        self.assertEqual(retail_payment_account(self.branch, "Cash"), "113105")
        self.assertEqual(retail_payment_account(self.branch, "Beam Card"), "113115")
        self.assertEqual(retail_payment_account(self.branch, "Custom · QR"), "113105")
