"""Edge cases the owner had already solved in Shopster's take-order page, found
missing on 2026-12-08: a pickup carries no delivery fee, an edit never
re-prices what was sold, an imported order with variants can be saved, an
order with no time still reaches the kitchen, a Beam payment is never lost,
stale payment links are switched off, and a reward is not taken off the
delivery fee.

Run:
    python manage.py test bravepos.tests.test_cs_edge_cases --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from bravepos import cs_orders
from bravepos.models import CsOrder, CsSlip, Driver, Product
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_cs_take_order_api import made, state
from bravepos.tests.test_user_management_and_audit import make_user, sign_in


def as_the_page_sends(cs, **over):
    """What the take-order page posts back for an order it just loaded."""
    data = {"customer_name": cs.customer_name, "phone": cs.phone, "source": cs.source,
            "chat_url": cs.chat_url, "tags": list(cs.tags or []),
            "items": [{"product_id": it.get("product_id"), "name": it.get("name"), "qty": it["qty"],
                       "add_ons": it.get("add_ons") or []} for it in cs.items],
            "is_delivery": cs.is_delivery, "delivery_at": cs.delivery_at,
            "pickup_branch_id": str(cs.pickup_branch_id), "address": cs.address,
            "lat": str(cs.lat) if cs.lat is not None else None,
            "lng": str(cs.lng) if cs.lng is not None else None,
            "delivery_fee": str(cs.delivery_fee), "payment_method": cs.payment_method}
    data.update(over)
    return data


class PickupTests(CsOrderTestCase):
    def test_a_pickup_has_no_delivery_fee_quote_or_driver_whatever_is_sent(self):
        driver = Driver.objects.create(name="Navee Car")
        cs = self.draft(driver_id=str(driver.id), delivery_quote="100")
        cs = cs_orders.save_draft(as_the_page_sends(cs, is_delivery=False, delivery_fee="120",
                                                    pickup_branch_id=str(self.bio.id)), self.agent, cs=cs)
        self.assertEqual((cs.delivery_fee, cs.delivery_quote, cs.driver), (Decimal("0"), None, None))
        self.assertEqual(cs.total, Decimal("1440.00"))      # 1560 − 120 delivery

    def test_the_summary_names_no_recipient_for_a_pickup(self):
        cs = self.draft(recipient_name="Nok", is_delivery=False, pickup_branch_id=str(self.bio.id))
        self.assertNotIn("Nok", cs_orders.summary(cs, "en"))


class KeepsWhatWasSoldTests(CsOrderTestCase):
    def test_a_note_only_edit_after_a_price_change_keeps_the_bill(self):
        cs = cs_orders.place(self.draft(), self.agent)
        bill = cs.order.order_number
        Product.objects.filter(pk=self.cookie.pk).update(price=Decimal("120"))
        cs = cs_orders.edit_placed(cs, as_the_page_sends(cs, internal_note="gate B"), self.agent)
        self.assertEqual(cs.order.order_number, bill)
        self.assertEqual(cs.total, Decimal("1560.00"))

    def test_more_of_a_line_keeps_its_price_and_a_new_line_takes_todays(self):
        cs = cs_orders.place(self.draft(), self.agent)
        Product.objects.filter(pk=self.cookie.pk).update(price=Decimal("120"))
        data = as_the_page_sends(cs)
        data["items"][1]["qty"] = 3                                   # cookies at 95
        data["items"].append({"product_id": str(self.cake.id), "qty": 1})   # a plain cake, new
        cs = cs_orders.edit_placed(cs, data, self.agent)
        self.assertEqual([(i["name"], i["price"], i["qty"]) for i in cs.items],
                         [("Forest Fairy Cake", "1200.00", 1), ("Red Velvet Cookie", "95.00", 3),
                          ("Forest Fairy Cake", "1200.00", 1)])

    def test_an_imported_order_with_a_variant_and_an_unknown_product_can_be_saved(self):
        cs = cs_orders.place(self.draft(), self.agent)
        CsOrder.objects.filter(pk=cs.pk).update(
            order=None, shopster_order_id=328785, shopster_billing={"peak": True},
            items=[{"product_id": str(self.cake.id), "name": "Forest Fairy Cake", "price": "1100.00", "qty": 1,
                    "add_ons": [{"add_on_id": None, "name": "2 lb", "price": "0.00", "qty": 1}]},
                   {"product_id": None, "name": "Old Shopster thing", "price": "300.00", "qty": 1,
                    "add_ons": []}])
        cs.refresh_from_db()
        with mock.patch.object(cs_orders, "take_over") as took:
            cs = cs_orders.edit_placed(cs, as_the_page_sends(cs, internal_note="call first"), self.agent)
        took.assert_not_called()                 # Shopster's bill stands
        self.assertEqual([i["name"] for i in cs.items], ["Forest Fairy Cake", "Old Shopster thing"])
        self.assertEqual(cs.items[0]["add_ons"][0]["name"], "2 lb")


class NoTimeTests(CsOrderTestCase):
    def test_an_order_placed_with_no_time_is_given_now_and_reaches_the_kitchen(self):
        cs = cs_orders.place(self.draft(source="shop", tags=["staff_only"], delivery_at=None, chat_url="",
                                        payment_method="cash", is_delivery=False,
                                        pickup_branch_id=str(self.bio.id)), self.agent)
        self.assertIsNotNone(cs.delivery_at)
        self.assertEqual(len(cs_orders.claim_due_slips(self.cs, "tablet")), 1)


@mock.patch("bravepos.gateways.beam_disable_link")
@mock.patch("bravepos.gateways.beam_get_link")
@mock.patch("bravepos.gateways.beam_create_link")
class BeamTests(CsOrderTestCase):
    def linked(self, create, **over):
        cs = self.draft(payment_method="beam_qr", **over)
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        return CsOrder.objects.get(pk=cs.pk)

    def test_a_payment_on_a_draft_that_cannot_be_placed_is_still_recorded(self, create, get, disable):
        cs = self.linked(create)
        cs.chat_url = ""                       # now unplaceable (LINE needs its chat link)
        cs.save()
        cs = cs_orders.record_beam_payment(cs, cs.total)
        self.assertEqual((cs.status, cs.paid_amount), ("draft", cs.total))
        cs.chat_url = "https://chat.rollingpinn.com/app/1"
        cs.save()
        cs = cs_orders.place(cs, self.agent)    # CS fixes it and places it
        self.assertEqual(cs.status, "placed")

    def test_changing_the_total_switches_the_old_link_off(self, create, get, disable):
        cs = self.linked(create)
        cs = cs_orders.save_draft(as_the_page_sends(cs, delivery_fee="200"), self.agent, cs=cs)
        disable.assert_called_once()
        self.assertEqual([l["status"] for l in cs.beam_links], ["disabled"])

    def test_switching_qr_to_card_or_to_transfer_switches_the_link_off(self, create, get, disable):
        cs = self.linked(create)
        cs = cs_orders.save_draft(as_the_page_sends(cs, payment_method="transfer"), self.agent, cs=cs)
        self.assertEqual([l["status"] for l in cs.beam_links], ["disabled"])

    def test_a_save_that_changes_nothing_owed_keeps_the_link(self, create, get, disable):
        cs = self.linked(create)
        cs = cs_orders.save_draft(as_the_page_sends(cs, internal_note="ring twice"), self.agent, cs=cs)
        disable.assert_not_called()
        self.assertEqual([l["status"] for l in cs.beam_links], ["active"])

    def test_an_order_paid_through_beam_keeps_its_payment_method(self, create, get, disable):
        cs = self.linked(create)
        get.return_value = state("successful", cs.total)
        cs = cs_orders.sync_beam_links(cs)
        self.assertEqual(cs.status, "placed")
        with self.assertRaisesMessage(cs_orders.CsOrderError, "its payment method stays"):
            cs_orders.edit_placed(cs, as_the_page_sends(cs, payment_method="cash"), self.agent)


class RewardTests(CsOrderTestCase):
    def test_a_percent_reward_is_not_taken_off_the_delivery_fee(self):
        cs = self.draft(crm_reward={"kind": "percent", "discount_value": "10", "title": "10% off"})
        # 10% of 1440 (cake 1200 + sign 50 + cookies 190), not of 1560 with delivery.
        self.assertEqual(cs.reward_discount, Decimal("144.00"))


def jpeg():
    out = BytesIO()
    Image.new("RGB", (40, 30), "white").save(out, "JPEG")
    return SimpleUploadedFile("ref.jpg", out.getvalue(), content_type="image/jpeg")


class ReferencePhotoTests(CsOrderTestCase):
    """Shopster's "Reference File", kept on the order (owner, 2026-12-08);
    customisation text goes in the order's customer note."""

    def test_a_reference_photo_is_kept_shown_on_the_slip_and_not_a_transfer_slip(self):
        cs = self.draft(payment_method="cash")
        cs_orders.add_slip(cs, jpeg(), self.agent, kind="reference")
        self.assertIn("  --- Reference File: Attached", cs_orders.slip_lines(cs))
        cs.payment_method = "transfer"
        cs.save()
        self.assertIn("A transfer needs its payment slip.", cs_orders.placing_errors(cs))

    def test_reference_photos_upload_and_come_off_through_the_page(self):
        client = Client()
        # A Customer service login: the role's URL allow-list must carry both.
        sign_in(client, make_user(username="ploy", email="ploy@example.com", role="cs"))
        cs = self.draft()
        response = client.post(reverse("backoffice:cs_order_slip_upload", args=[cs.id]),
                               {"kind": "reference", "slip": [jpeg(), jpeg()]})
        self.assertEqual(response.status_code, 200)
        refs = response.json()["references"]
        self.assertEqual(len(refs), 2)
        self.assertEqual(len(response.json()["slips"]), 1)       # the transfer slip, untouched
        response = client.post(reverse("backoffice:cs_order_reference_remove", args=[cs.id, refs[0]["id"]]))
        self.assertEqual(len(response.json()["references"]), 1)
        self.assertEqual(CsSlip.objects.filter(cs_order=cs, kind="payment").count(), 1)


class ReprintTests(CsOrderTestCase):
    """Only what the kitchen slip shows prints it again (Shopster's rule)."""

    def printed(self):
        cs = cs_orders.place(self.draft(), self.agent)
        CsOrder.objects.filter(pk=cs.pk).update(printed_at=timezone.now())
        cs.refresh_from_db()
        return cs

    def test_an_internal_note_or_delivery_info_edit_does_not_reprint(self):
        cs = self.printed()
        cs = cs_orders.edit_placed(cs, {"internal_note": "gate B", "address_info": "Floor 3"}, self.agent)
        self.assertFalse(cs.needs_reprint)

    def test_a_new_time_reprints(self):
        cs = self.printed()
        cs = cs_orders.edit_placed(cs, {"delivery_at": cs.delivery_at + datetime.timedelta(hours=2)}, self.agent)
        self.assertTrue(cs.needs_reprint)

    def test_a_reprint_already_waiting_is_not_lost_by_a_later_edit(self):
        cs = self.printed()
        cs = cs_orders.edit_placed(cs, {"customer_note": "No nuts"}, self.agent)
        cs = cs_orders.edit_placed(cs, {"internal_note": "gate B"}, self.agent)
        self.assertTrue(cs.needs_reprint)
