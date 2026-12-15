"""How CS sales are filed to PEAK: one receipt a day per channel, the 60%
internal receipts, the monthly HR receipt, the corporate orders never filed,
and the reissue flag landing on the right receipt.

Run:
    python manage.py test bravepos.tests.test_cs_peak --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import json
import os
from datetime import datetime, time as dt_time, timedelta
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from bravepos import cs_orders, cs_peak
from bravepos.models import ConsolidatedReceipt, Order, OrderItem
from bravepos.peak import _payment_method
from bravepos.tests.test_consolidation_reissue import CONTACT_ID, FakePeak
from bravepos.tests.test_cs_orders import CsOrderTestCase

# The default draft: Forest Fairy Cake 1200 + Congrats sign 50, 2 × cookie 95,
# delivery 120 → 1560.


def noon(day):
    return timezone.make_aware(datetime.combine(day, dt_time(12)))


class CsPeakTestCase(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.yesterday = timezone.localdate() - timedelta(days=1)

    def placed(self, day=None, **over):
        """A paid CS order whose sale was rung on ``day`` (default yesterday)."""
        cs = self.draft(**over)
        if cs.payment_method in cs_orders.BEAM:
            cs = cs_orders.record_beam_payment(cs, cs.total)
        else:
            cs = cs_orders.place(cs, self.agent)
        Order.objects.filter(pk=cs.order_id).update(created_at=noon(day or self.yesterday))
        cs.refresh_from_db()
        return cs

    def payload(self, day=None):
        out = StringIO()
        call_command("consolidate_daily", "--date", (day or self.yesterday).isoformat(),
                     "--json", stdout=out, stderr=StringIO())
        return json.loads(out.getvalue())["days"][0]

    def receipts(self, day=None):
        return {(b["branch_name"], b["channel"]): b for b in self.payload(day)["branches"]}

    def issue(self, fake):
        with fake.patch(), mock.patch.dict(os.environ, {"PEAK_BRAVEPOS_CONTACT_ID": CONTACT_ID}):
            call_command("consolidate_daily", "--issue", stdout=StringIO(), stderr=StringIO())


class ChannelReceiptTests(CsPeakTestCase):
    def test_one_receipt_per_channel_with_its_revenue_account(self):
        self.placed(source="line", payment_method="transfer")
        self.placed(source="line", payment_method="cash")
        self.placed(source="instagram", payment_method="cash")
        receipts = self.receipts()
        self.assertEqual(set(receipts), {("Biohouse CS team", "line"),
                                         ("Biohouse CS team", "instagram")})
        line = receipts[("Biohouse CS team", "line")]
        self.assertEqual(line["order_count"], 2)
        self.assertEqual({i["account_code"] for i in line["items"]}, {"410109"})
        # The delivery fee is a line under the channel's account.
        self.assertIn(("Delivery fee", 240.0), [(i["name"], i["gross"]) for i in line["items"]])
        self.assertEqual(line["peak_payments"], [{"account": "BSV003", "amount": 1560.0},
                                                 {"account": "CSH001", "amount": 1560.0}])

    def test_beam_goes_to_the_beam_receivable_and_tiktok_to_its_own(self):
        self.placed(source="line", payment_method="beam_qr")
        self.placed(source="tiktok_shop", payment_method="transfer")
        receipts = self.receipts()
        line = receipts[("Biohouse CS team", "line")]
        tiktok = receipts[("Biohouse CS team", "tiktok_shop")]
        self.assertEqual([p["account"] for p in line["peak_payments"]], ["113115"])
        self.assertEqual(tiktok["peak_payments"], [{"account": "113114", "amount": 1560.0}])
        self.assertEqual({i["account_code"] for i in tiktok["items"]}, {"410114"})

    def test_an_extra_charge_is_filed_under_one_name(self):
        self.placed(extra_charge="100", extra_charge_reason="Rush, call before 9")
        line = self.receipts()[("Biohouse CS team", "line")]
        names = [i["name"] for i in line["items"]]
        self.assertIn("Extra charge", names)
        self.assertNotIn("Rush, call before 9", names)

    def test_no_corporate_order_is_filed_but_each_is_noted(self):
        # Owner, 2026-12-15 (confirmed with CS and accounting): accounting
        # keeps corporate orders in PEAK directly, whatever the tag.
        self.placed(source="corporate", tags=["no_receipt_corporate"], chat_url="")
        self.placed(source="corporate", tags=["advance_corporate"], chat_url="")
        self.placed(source="corporate", tags=["corporate"], chat_url="")
        untagged = self.placed(source="corporate", tags=[], chat_url="")
        self.assertEqual(untagged.source, "corporate")
        self.placed(source="line")
        day = self.payload()
        self.assertEqual([b["channel"] for b in day["branches"]], ["line"])
        self.assertEqual(day["not_filed"][0]["count"], 4)

    def test_free_with_a_corporate_tag_is_not_filed_either(self):
        cs = self.placed(source="line", tags=["free", "corporate"], chat_url="")
        self.assertEqual(cs.source, "compensation")       # FREE still sets the source
        self.assertIsNone(cs_peak.channel_for(cs))

    def test_a_retail_branch_is_filed_as_before(self):
        order = Order.objects.create(branch=self.bio, order_number="PS1", subtotal=Decimal("95"),
                                     total=Decimal("95"), payment_method="Cash",
                                     paid_amount=Decimal("95"), status="completed", staff="C")
        OrderItem.objects.create(order=order, name="Cookie", price=Decimal("95"), qty=1)
        Order.objects.filter(pk=order.pk).update(created_at=noon(self.yesterday))
        bio = self.receipts()[("BIO HOUSE", "")]
        self.assertEqual(bio["peak_payments"], [{"account": "BSV003", "amount": 95.0}])
        self.assertIsNone(bio["items"][0]["account_code"])


class InternalReceiptTests(CsPeakTestCase):
    def test_marketing_and_compensation_share_one_receipt_at_sixty_percent(self):
        self.placed(source="marketing", payment_method="cash", chat_url="")
        self.placed(source="compensation", payment_method="cash", chat_url="")
        receipts = self.receipts()
        self.assertEqual(list(receipts), [("Biohouse CS team", "internal")])
        internal = receipts[("Biohouse CS team", "internal")]
        # (1560 − 120 delivery) × 60% + 120 = 984 each.
        self.assertEqual(internal["grand_total"], 1968.0)
        self.assertEqual(internal["peak_payments"], [{"account": "510127", "amount": 1968.0}])
        self.assertEqual({i["account_code"] for i in internal["items"]}, {"410111", "410120"})
        prices = {(i["name"], i["account_code"]): i["unit_price"] for i in internal["items"]}
        self.assertEqual(prices[("Delivery fee", "410111")], 120.0)       # whole
        self.assertEqual(prices[("Red Velvet Cookie", "410111")], 57.0)   # 95 × 60%

    def test_hr_is_filed_once_a_month_on_the_last_day(self):
        month_end = cs_peak.month_end(self.yesterday.replace(day=1) - timedelta(days=1))
        early = month_end.replace(day=3)
        self.placed(day=early, source="hr", payment_method="cash", chat_url="")
        self.placed(day=month_end, source="hr", payment_method="cash", chat_url="")
        self.assertEqual(self.payload(early)["branches"], [])
        self.assertEqual(self.payload(early)["not_filed"][0]["reason"], "on this month's HR receipt")
        hr = self.receipts(month_end)[("Biohouse CS team", "hr")]
        self.assertEqual(hr["order_count"], 2)
        self.assertEqual(hr["peak_payments"], [{"account": "530112", "amount": 1968.0}])
        self.assertEqual({i["account_code"] for i in hr["items"]}, {"410118"})


class IssueTests(CsPeakTestCase):
    def test_issuing_files_one_receipt_per_channel_with_split_payments(self):
        self.placed(source="line", payment_method="beam_qr")
        self.placed(source="line", payment_method="transfer")
        self.placed(source="marketing", payment_method="cash", chat_url="")
        fake = FakePeak()
        self.issue(fake)
        self.assertEqual(len(fake.enqueued), 2)
        by_tag = {next(t for t in r["tags"] if t.startswith("channel:")): r for r in fake.enqueued}
        line = by_tag["channel:line"]
        self.assertEqual(line["paidPayments"]["payments"][0]["accountCode"], "113115")
        self.assertEqual(line["paidPayments"]["payments"][1]["code"], "BSV003")
        self.assertIn("LINE", line["remark"])
        self.assertEqual({p["accountCode"] for p in line["products"]}, {"410109"})
        # The delivery fee is filed under instamator's standing "Shipping Price" product.
        self.assertIn("P01783", [p["productCode"] for p in line["products"] if p["name"] == "Delivery fee"])
        internal = by_tag["channel:internal"]
        self.assertEqual(internal["paidPayments"]["payments"][0],
                         {"accountCode": "510127", "amount": 984.0,
                          "paymentMethod": {"accountCode": "510127", "amount": 984.0}})
        self.assertEqual(
            sorted(ConsolidatedReceipt.objects.values_list("channel", flat=True)), ["internal", "line"])

    def test_peak_codes_and_account_numbers_are_sent_the_right_way(self):
        self.assertEqual(_payment_method("CSH001", 1.0), {"code": "CSH001", "amount": 1.0})
        self.assertEqual(_payment_method("BSV003", 1.0), {"code": "BSV003", "amount": 1.0})
        self.assertEqual(_payment_method("113115", 1.0), {"accountCode": "113115", "amount": 1.0})
        self.assertEqual(_payment_method("", 1.0), {"code": "BSV003", "amount": 1.0})


class ReissueTests(CsPeakTestCase):
    def filed(self, day, channel):
        return ConsolidatedReceipt.objects.create(branch=self.cs, date=day, channel=channel,
                                                  peak_queue_id=f"q-{channel}")

    def test_cancelling_flags_only_its_channel(self):
        cs = self.placed(source="line")
        line, ig = self.filed(self.yesterday, "line"), self.filed(self.yesterday, "instagram")
        cs_orders.cancel(cs, self.agent)
        line.refresh_from_db(), ig.refresh_from_db()
        self.assertTrue(line.needs_reissue)
        self.assertFalse(ig.needs_reissue)

    def test_moving_an_order_to_another_source_re_rings_and_flags_the_old_receipt(self):
        cs = self.placed(source="line")
        bill = cs.order.order_number
        line = self.filed(self.yesterday, "line")
        cs = cs_orders.edit_placed(cs, {"source": "instagram"}, self.agent)
        self.assertNotEqual(cs.order.order_number, bill)
        line.refresh_from_db()
        self.assertTrue(line.needs_reissue)

    def test_an_hr_void_flags_the_month_receipt(self):
        cs = self.placed(source="hr", payment_method="cash", chat_url="")
        hr = self.filed(cs_peak.month_end(self.yesterday), "hr")
        cs_orders.cancel(cs, self.agent)
        hr.refresh_from_db()
        self.assertTrue(hr.needs_reissue)

    def test_a_never_filed_order_flags_nothing(self):
        cs = self.placed(source="corporate", tags=["no_receipt_corporate"], chat_url="")
        corporate = self.filed(self.yesterday, "corporate")
        cs_orders.cancel(cs, self.agent)
        corporate.refresh_from_db()
        self.assertFalse(corporate.needs_reissue)

    def test_the_sweep_rebuilds_just_that_channel(self):
        day = self.yesterday - timedelta(days=2)     # the sweep corrects any date
        keep = self.placed(day=day, source="line")
        gone = self.placed(day=day, source="line")
        self.placed(day=day, source="instagram")
        line = self.filed(day, "line")
        line.response = {"PeakReceipts": {"receipts": [{"code": "RT-old"}]}}
        line.save()
        cs_orders.cancel(gone, self.agent)
        fake = FakePeak()
        self.issue(fake)
        self.assertEqual(fake.voided, ["RT-old"])
        self.assertEqual(len(fake.enqueued), 1)
        self.assertIn("channel:line", fake.enqueued[0]["tags"])
        line.refresh_from_db()
        self.assertEqual([o.id for o in line.orders.all()], [keep.order_id])
