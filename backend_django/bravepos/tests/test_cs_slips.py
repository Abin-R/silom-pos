"""Kitchen slips for CS orders: printed by the till signed in to the CS
branch, 48 hours before the delivery time, once; again when the order is
edited or CS asks; and a CANCELLED slip when a printed order is cancelled.

Run:
    python manage.py test bravepos.tests.test_cs_slips --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime
import json

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bravepos import cs_orders
from bravepos.models import AddOnCategory, BranchSession, CsOrder, Driver, Staff
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import sign_in


def hours(n):
    return timezone.now() + datetime.timedelta(hours=n)


class SlipTestCase(CsOrderTestCase):
    def placed(self, when=None, **over):
        return cs_orders.place(self.draft(delivery_at=when or hours(24), **over), self.agent)

    def claim(self, now=None, branch=None):
        return cs_orders.claim_due_slips(branch or self.cs, "tablet-1", now=now)


class DueTests(SlipTestCase):
    def test_a_placed_order_prints_once_within_48_hours(self):
        cs = self.placed(hours(24), driver_id=str(Driver.objects.create(name="Navee").id))
        slips = self.claim()
        self.assertEqual([(s["reference"], s["kind"]) for s in slips], [(cs.reference, "new")])
        self.assertEqual(self.claim(), [])
        cs.refresh_from_db()
        self.assertIsNotNone(cs.printed_at)
        self.assertEqual(cs.print_claimed_by, "tablet-1")

    def test_the_slip_carries_what_the_kitchen_needs(self):
        self.placed(hours(5), customer_note="Write 'Happy birthday Nok'", recipient_name="Nok")
        slip = self.claim()[0]
        self.assertEqual([(i["name"], i["qty"], i.get("addon", False)) for i in slip["items"]],
                         [("Forest Fairy Cake", 1, False), ("Congrats sign", 1, True),
                          ("Red Velvet Cookie", 2, False)])
        self.assertTrue(slip["is_delivery"])
        self.assertEqual(slip["address"], "1 Silom Rd")
        self.assertIn("Nok", slip["recipient"])
        self.assertEqual(slip["customer_note"], "Write 'Happy birthday Nok'")
        self.assertTrue(slip["when"])

    def test_the_slip_prints_in_shopsters_layout(self):
        # The kitchen's slip of years (instamator get_data_for_print + the POS
        # app's PrintOrders), kept as it was (owner, 2026-12-08).
        group = AddOnCategory.objects.create(branch=self.cs, name="Sign")
        group.add_ons.add(self.sign)
        group.products.add(self.cake)
        when = timezone.make_aware(datetime.datetime.combine(
            timezone.localdate() + datetime.timedelta(days=1), datetime.time(14, 0)))
        self.placed(when, customer_note="Happy birthday Nok", internal_note="Call first",
                    recipient_name="Nok", recipient_phone="0899999999")
        day = timezone.localtime(when).strftime("%d/%m/%Y")
        self.assertEqual(self.claim(now=when - datetime.timedelta(hours=1))[0]["lines"], [
            "(LINE) #CS000001",
            "Buyer Name: Khun Ploy", "Buyer Tel: 0812345678",
            "Recipient Name: Nok", "Recipient Phone: 0899999999",
            "Address: 1 Silom Rd",
            "------------------------", "",
            "Nok",
            "(LINE) #CS000001",
            "Billing Name: Khun Ploy", "Billing Tel: 0812345678",
            f"Delivery at: {day}, 14:00",
            "Recipient Name: Nok", "Recipient Phone: 0899999999",
            "Address: 1 Silom Rd",
            "Items:",
            "\u2022 1x - Forest Fairy Cake", "  --- Sign: Congrats sign",
            "\u2022 2x - Red Velvet Cookie",
            "", "TOTAL PRODUCTS: 3", "",
            "Comments:Happy birthday Nok",
            "************************", "************************", "Call first",
            "========================",
        ])

    def test_the_whole_comment_prints_in_bold(self):
        # Owner, 2026-12-15: the customer's comment stands out on the slip.
        self.placed(customer_note="#Mini Snowflake 10\n#Santa 10", internal_note="Call first")
        slip = self.claim()[0]
        self.assertEqual([slip["lines"][i] for i in slip["bold_lines"]],
                         ["Comments:#Mini Snowflake 10\n#Santa 10"])
        cs = self.placed(customer_note="")
        self.assertEqual(cs_orders.slip(cs)["bold_lines"], [])

    def test_a_pickup_edit_and_a_cancel_are_marked_as_shopster_marked_them(self):
        cs = self.placed(is_delivery=False, pickup_branch_id=str(self.bio.id))
        lines = cs_orders.slip_lines(cs, "reprint")
        self.assertEqual(lines[:3], ["(LINE) #CS000001", "(PickUp)", "((Edited))"])
        self.assertFalse(any(l.startswith("Address:") for l in lines))
        self.assertIn("PickUp at", next(l for l in lines if l.startswith("PickUp at")))
        self.assertEqual(cs_orders.slip_lines(cs, "cancelled")[0], "(Cancelled) (LINE) #CS000001")

    def test_an_order_further_out_waits_until_48_hours_before(self):
        cs = self.placed(hours(72))
        self.assertEqual(self.claim(), [])
        later = timezone.now() + datetime.timedelta(hours=25)
        self.assertEqual([s["reference"] for s in self.claim(now=later)], [cs.reference])

    def test_a_draft_never_prints(self):
        self.draft(delivery_at=hours(2))
        self.assertEqual(self.claim(), [])

    def test_only_the_cs_branch_prints_them(self):
        self.placed()
        self.assertEqual(self.claim(branch=self.bio), [])
        self.assertEqual(len(self.claim()), 1)


class ReprintTests(SlipTestCase):
    def test_an_edit_after_printing_prints_a_reprint(self):
        cs = self.placed()
        self.claim()
        cs_orders.edit_placed(CsOrder.objects.get(pk=cs.pk), {"customer_note": "No nuts"}, self.agent)
        slips = self.claim()
        self.assertEqual([(s["kind"], s["customer_note"]) for s in slips], [("reprint", "No nuts")])
        self.assertEqual(self.claim(), [])

    def test_an_edit_before_printing_just_prints_the_latest(self):
        cs = self.placed(hours(72))
        cs_orders.edit_placed(cs, {"customer_note": "No nuts"}, self.agent)
        later = timezone.now() + datetime.timedelta(hours=25)
        self.assertEqual([s["kind"] for s in self.claim(now=later)], ["new"])

    def test_cancelling_a_printed_order_prints_a_cancelled_slip(self):
        cs = self.placed()
        self.claim()
        cs_orders.cancel(CsOrder.objects.get(pk=cs.pk), self.agent)
        self.assertEqual([s["kind"] for s in self.claim()], ["cancelled"])

    def test_cancelling_before_printing_prints_nothing(self):
        cs = self.placed()
        cs_orders.cancel(cs, self.agent)
        self.assertEqual(self.claim(), [])

    def test_cs_can_ask_for_the_slip_again(self):
        cs = self.placed()
        self.claim()
        cs_orders.request_reprint(CsOrder.objects.get(pk=cs.pk), self.agent)
        self.assertEqual([s["kind"] for s in self.claim()], ["reprint"])

    def test_asking_before_it_printed_is_refused(self):
        cs = self.placed(hours(72))
        with self.assertRaisesMessage(cs_orders.CsOrderError, "has not printed yet"):
            cs_orders.request_reprint(cs, self.agent)


class EndpointTests(SlipTestCase):
    def session(self, branch):
        staff = Staff.objects.create(name="Tablet", email=f"t-{branch.pk}@test.local",
                                     password_hash="x", role="cashier")
        staff.branches.add(branch)
        return BranchSession.objects.create(token=f"tok{branch.pk.hex}"[:36], branch=branch, staff=staff)

    def get(self, session):
        return self.client.get("/api/cs-slips/pending",
                               HTTP_AUTHORIZATION=f"Bearer {session.token}")

    def test_the_cs_tablet_gets_its_slips_and_others_get_none(self):
        cs = self.placed()
        other = self.get(self.session(self.bio))
        self.assertEqual((other.status_code, other.json()), (200, []))
        mine = self.get(self.session(self.cs))
        self.assertEqual([s["reference"] for s in mine.json()], [cs.reference])

    def test_the_branch_list_says_which_branch_is_cs(self):
        response = self.client.get("/api/branches", HTTP_AUTHORIZATION=f"Bearer {self.session(self.cs).token}")
        flags = {b["name"]: b["is_cs"] for b in response.json()}
        self.assertTrue(flags["Biohouse CS team"])
        self.assertFalse(flags["BIO HOUSE"])

    def test_the_backoffice_reprint_button(self):
        cs = self.placed()
        self.claim()
        client = Client()
        sign_in(client, self.agent)
        response = client.post(reverse("backoffice:cs_order_reprint", args=[cs.id]), "{}",
                               content_type="application/json")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["needs_reprint"])
        self.assertIsNotNone(response.json()["printed_at"])


class ConfirmedPrintingTests(SlipTestCase):
    """The Android background printer (``?confirm=1``): a slip counts as
    printed only when the tablet says so; one not confirmed is handed out
    again after ``SLIP_CONFIRM_HOLD``, so nothing is lost to a dropped
    connection, a printer that is off or an app killed mid-print."""

    def claim_c(self, now=None):
        return cs_orders.claim_due_slips(self.cs, "tablet-1", now=now, confirm=True)

    def test_a_confirmed_slip_is_printed_once(self):
        cs = self.placed()
        slip = self.claim_c()[0]
        self.assertEqual(self.claim_c(), [])                       # held for this tablet
        self.assertEqual(cs_orders.confirm_slip_printed(self.cs, cs.id, slip["claim"]), "printed")
        cs.refresh_from_db()
        self.assertIsNotNone(cs.printed_at)
        self.assertEqual(self.claim_c(now=timezone.now() + datetime.timedelta(minutes=10)), [])

    def test_an_unconfirmed_slip_comes_back_after_the_hold(self):
        cs = self.placed()
        self.claim_c()                                             # printer off: never confirmed
        cs.refresh_from_db()
        self.assertIsNone(cs.printed_at)
        later = timezone.now() + cs_orders.SLIP_CONFIRM_HOLD + datetime.timedelta(seconds=1)
        again = self.claim_c(now=later)
        self.assertEqual([(s["reference"], s["kind"]) for s in again], [(cs.reference, "new")])

    def test_an_edit_while_it_prints_brings_a_reprint(self):
        cs = self.placed()
        slip = self.claim_c()[0]
        cs = cs_orders.edit_placed(cs, {"customer_note": "No nuts"}, self.agent)
        self.assertEqual(cs_orders.confirm_slip_printed(self.cs, cs.id, slip["claim"]), "reprint")
        self.assertEqual([s["kind"] for s in self.claim_c()], ["reprint"])

    def test_a_cancel_while_it_prints_brings_a_cancelled_slip(self):
        cs = self.placed()
        slip = self.claim_c()[0]
        cs_orders.cancel(cs, self.agent)
        cs_orders.confirm_slip_printed(self.cs, cs.id, slip["claim"])
        self.assertEqual([s["kind"] for s in self.claim_c()], ["cancelled"])

    def test_a_reprint_is_held_and_confirmed_the_same_way(self):
        cs = self.placed()
        cs_orders.confirm_slip_printed(self.cs, cs.id, self.claim_c()[0]["claim"])
        cs = cs_orders.edit_placed(CsOrder.objects.get(pk=cs.pk), {"customer_note": "No nuts"}, self.agent)
        slip = self.claim_c()[0]
        self.assertEqual(slip["kind"], "reprint")
        self.assertEqual(cs_orders.confirm_slip_printed(self.cs, cs.id, slip["claim"]), "printed")
        self.assertFalse(CsOrder.objects.get(pk=cs.pk).needs_reprint)

    def test_the_read_only_cs_tablet_may_confirm_through_the_api(self):
        cs = self.placed()
        staff = Staff.objects.create(name="Tablet", email="t@test.local", password_hash="x", role="cashier")
        staff.branches.add(self.cs)
        session = BranchSession.objects.create(token="tokcsconfirm", branch=self.cs, staff=staff)
        auth = {"HTTP_AUTHORIZATION": f"Bearer {session.token}"}
        slips = self.client.get("/api/cs-slips/pending?confirm=1", **auth).json()
        self.assertEqual(len(slips), 1)
        response = self.client.post(f"/api/cs-slips/{cs.id}/printed", {"claim": slips[0]["claim"]},
                                    content_type="application/json", **auth)
        self.assertEqual((response.status_code, response.json()), (200, {"result": "printed"}))

    def test_an_older_app_without_confirm_works_as_before(self):
        cs = self.placed()
        self.assertNotIn("claim", self.claim()[0])
        cs.refresh_from_db()
        self.assertIsNotNone(cs.printed_at)


class TillReprintTests(EndpointTests):
    """Re-print on the CS tablet prints the CS order's kitchen slip, not the
    customer receipt, and leaves the print queue alone."""

    def reprint(self, order_id, branch=None):
        session = self.session(branch or self.cs)
        return self.client.get(f"/api/cs-slips/for-order/{order_id}",
                               HTTP_AUTHORIZATION=f"Bearer {session.token}")

    def test_a_printed_order_reprints_its_kitchen_slip(self):
        cs = self.placed()
        self.claim()
        cs.refresh_from_db()
        self.assertIsNotNone(cs.order_id)
        response = self.reprint(cs.order_id)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()["reference"], response.json()["kind"]), (cs.reference, "new"))
        self.assertEqual(response.json()["lines"][0], f"(LINE) #{cs.reference}")
        cs.refresh_from_db()
        self.assertFalse(cs.needs_reprint)
        self.assertEqual(self.claim(), [])                      # the queue is untouched

    def test_a_cancelled_order_reprints_its_cancelled_slip(self):
        cs = self.placed()
        self.claim()
        order_id = CsOrder.objects.get(pk=cs.pk).order_id
        cs_orders.cancel(CsOrder.objects.get(pk=cs.pk), self.agent)
        self.assertEqual(self.reprint(order_id).json()["kind"], "cancelled")

    def test_a_bill_an_edit_replaced_still_finds_its_order(self):
        cs = self.placed()
        self.claim()
        old = CsOrder.objects.get(pk=cs.pk).order_id
        cs_orders.edit_placed(CsOrder.objects.get(pk=cs.pk), {"delivery_fee": "150"}, self.agent)
        cs.refresh_from_db()
        self.assertNotEqual(cs.order_id, old)                   # the fee change re-rang the sale
        self.assertEqual(self.reprint(old).json()["reference"], cs.reference)

    def test_a_slip_not_printed_yet_is_refused(self):
        cs = self.placed(hours(72))
        cs.refresh_from_db()
        response = self.reprint(cs.order_id)
        self.assertEqual(response.status_code, 400)
        self.assertIn("has not printed yet", response.json()["detail"])

    def test_a_bill_that_is_not_a_cs_order_is_404(self):
        response = self.reprint("00000000-0000-0000-0000-000000000000")
        self.assertEqual(response.status_code, 404)

    def test_other_branches_get_no_slip(self):
        cs = self.placed()
        self.claim()
        cs.refresh_from_db()
        self.assertEqual(self.reprint(cs.order_id, branch=self.bio).status_code, 400)
