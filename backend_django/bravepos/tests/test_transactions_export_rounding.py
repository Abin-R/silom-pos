"""The Sales-by-Bill export's Rounding column carries each bill's rounding.

It used to be a hard 0, so Grand Total equalled Net Total and the export
disagreed with the dashboard by the bills' whole-baht rounding.  Rounding is
now paid total − net (with any card surcharge taken off first, since that is
not rounding), and Grand Total = net + rounding.

Run:
    python manage.py test bravepos.tests.test_transactions_export_rounding \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import csv
import io
from decimal import Decimal

from django.test import TestCase
from django.urls import reverse

from bravepos.models import Branch, Order, Settings, Staff


class ExportRoundingTests(TestCase):

    @classmethod
    def setUpTestData(cls):
        admin = Staff(name="Round Admin", username="roundadmin",
                      email="roundadmin@therollingpinn.com", role="admin",
                      active=True, backoffice_access=True)
        admin.set_password("correct-horse-battery")
        admin.save()
        Settings.objects.get_or_create(id="shop")
        Branch.objects.update(active=False)  # the seeded EmQuartier
        cls.branch = Branch.objects.create(name="Silom", code="SLM")
        # 249.30 net, paid 249 -> rounded down 0.30
        Order.objects.create(order_number="R-1", branch=cls.branch,
                             payment_method="Cash", subtotal=Decimal("277.00"),
                             discount_amount=Decimal("27.70"), total=Decimal("249.00"),
                             vat_amount=Decimal("16.31"))
        # 99.60 net, paid 100 -> rounded up 0.40
        Order.objects.create(order_number="R-2", branch=cls.branch,
                             payment_method="Cash", subtotal=Decimal("99.60"),
                             total=Decimal("100.00"), vat_amount=Decimal("6.52"))
        # card: 300 goods + 6.42 surcharge, no rounding
        Order.objects.create(order_number="R-3", branch=cls.branch,
                             payment_method="Beam Card", subtotal=Decimal("300.00"),
                             total=Decimal("306.42"), processing_fee=Decimal("6.00"),
                             processing_fee_vat=Decimal("0.42"),
                             vat_amount=Decimal("19.63"))

    def setUp(self):
        self.assertTrue(self.client.login(
            username="roundadmin", password="correct-horse-battery"))

    def export(self):
        body = self.client.get(reverse("backoffice:transactions_export"),
                               {"branch": str(self.branch.id)}).content.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(body)))
        header = next(i for i, r in enumerate(rows) if r and r[0] == "No.")
        cols = rows[header]
        net, rnd, grand = (cols.index(c) for c in
                           ("Net Total (after discount)", "Rounding", "Grand Total"))
        bills = {r[3]: (r[net], r[rnd], r[grand])
                 for r in rows[header + 1:] if len(r) > 3 and r[3].startswith("R-")}
        summary = next(r for r in rows if len(r) > 2 and r[2] == "Summary")
        return bills, (summary[net], summary[rnd], summary[grand])

    def test_each_bill_carries_its_rounding(self):
        bills, _ = self.export()
        self.assertEqual(bills["R-1"], ("249.30", "-0.30", "249.00"))
        self.assertEqual(bills["R-2"], ("99.60", "0.40", "100.00"))

    def test_a_card_surcharge_is_not_rounding(self):
        bills, _ = self.export()
        self.assertEqual(bills["R-3"], ("300.00", "0.00", "300.00"))

    def test_summary_grand_is_net_plus_rounding(self):
        _, summary = self.export()
        self.assertEqual(summary, ("648.90", "0.10", "649.00"))
