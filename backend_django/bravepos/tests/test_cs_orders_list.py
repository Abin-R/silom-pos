"""The CS orders list, giving drivers to several orders at once, the drivers
page, and editing a placed order without re-ringing its sale when the bill
would not change.

Run:
    python manage.py test bravepos.tests.test_cs_orders_list --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime

from django.test import Client
from django.urls import reverse
from django.utils import timezone

from bravepos import cs_orders
from bravepos.models import CsOrder, Driver, Order
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import sign_in


def at(days, hour=10):
    day = timezone.localdate() + datetime.timedelta(days=days)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour)))


class AssignDriverTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.navee = Driver.objects.create(name="Navee Car")

    def test_delivery_orders_get_the_driver_and_no_sale_is_touched(self):
        placed = cs_orders.place(self.draft(), self.agent)
        draft = self.draft()
        bill = placed.order.order_number
        done, skipped = cs_orders.assign_driver([placed.id, draft.id], self.navee, self.agent)
        self.assertEqual(done, sorted([placed.reference, draft.reference]))
        self.assertEqual(skipped, [])
        placed.refresh_from_db()
        self.assertEqual(placed.driver, self.navee)
        self.assertEqual(placed.order.order_number, bill)
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(placed.sale_history, [])

    def test_pickups_and_cancelled_orders_are_skipped_with_a_reason(self):
        pickup = self.draft(is_delivery=False, pickup_branch_id=str(self.bio.id))
        gone = cs_orders.cancel(self.draft(), self.agent)
        done, skipped = cs_orders.assign_driver([pickup.id, gone.id], self.navee, self.agent)
        self.assertEqual(done, [])
        self.assertEqual(sorted(skipped), sorted([f"{pickup.reference} is a pickup",
                                                  f"{gone.reference} is cancelled"]))

    def test_none_takes_the_driver_off(self):
        cs = self.draft(driver_id=str(self.navee.id))
        cs_orders.assign_driver([cs.id], None, self.agent)
        cs.refresh_from_db()
        self.assertIsNone(cs.driver)

    def test_a_switched_off_driver_is_refused(self):
        self.navee.active = False
        self.navee.save()
        with self.assertRaises(cs_orders.CsOrderError):
            cs_orders.assign_driver([self.draft().id], self.navee, self.agent)


class EditPlacedResaleTests(CsOrderTestCase):
    def test_changing_only_the_time_address_or_driver_keeps_the_bill(self):
        cs = cs_orders.place(self.draft(), self.agent)
        bill = cs.order.order_number
        driver = Driver.objects.create(name="Navee Car")
        cs = cs_orders.edit_placed(cs, {"delivery_at": at(3), "address": "2 Sathorn Rd",
                                        "driver_id": str(driver.id), "internal_note": "gate B"},
                                   self.agent)
        self.assertEqual(cs.order.order_number, bill)
        self.assertEqual(cs.sale_history, [])
        self.assertEqual(Order.objects.filter(status="cancel").count(), 0)
        self.assertEqual(cs.address, "2 Sathorn Rd")

    def test_changing_what_is_bought_still_re_rings(self):
        cs = cs_orders.place(self.draft(), self.agent)
        bill = cs.order.order_number
        cs = cs_orders.edit_placed(cs, {"delivery_fee": "150"}, self.agent)
        self.assertNotEqual(cs.order.order_number, bill)
        self.assertEqual(cs.sale_history, [bill])


class PagesTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)
        self.navee = Driver.objects.create(name="Navee Car")

    def refs(self, response):
        return [r["cs"].reference for r in response.context["rows"]]

    def test_the_list_is_by_delivery_time_within_the_dates(self):
        late = self.draft(delivery_at=at(2, 15))
        early = self.draft(delivery_at=at(2, 9))
        far = self.draft(delivery_at=at(20))
        untimed = self.draft(delivery_at=None)
        response = self.client.get(reverse("backoffice:cs_orders"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.refs(response), [untimed.reference, early.reference, late.reference])
        self.assertNotIn(far.reference, self.refs(response))
        wider = self.client.get(reverse("backoffice:cs_orders"),
                                {"to": (timezone.localdate() + datetime.timedelta(days=30)).isoformat()})
        self.assertIn(far.reference, self.refs(wider))

    def test_open_hides_finished_orders_and_the_tabs_count_them(self):
        live = self.draft(delivery_at=at(1))
        gone = cs_orders.cancel(self.draft(delivery_at=at(1)), self.agent)
        response = self.client.get(reverse("backoffice:cs_orders"))
        self.assertEqual(self.refs(response), [live.reference])
        counts = {key: n for key, _, n in response.context["statuses"]}
        self.assertEqual((counts["open"], counts["cancelled"], counts["all"]), (1, 1, 2))
        cancelled = self.client.get(reverse("backoffice:cs_orders"), {"status": "cancelled"})
        self.assertEqual(self.refs(cancelled), [gone.reference])

    def test_search_finds_by_phone_or_reference_across_every_date(self):
        old = self.draft(delivery_at=at(-40), phone="0899999999")
        self.draft(delivery_at=at(1))
        response = self.client.get(reverse("backoffice:cs_orders"), {"q": "089 999 9999"})
        self.assertEqual(self.refs(response), [old.reference])
        response = self.client.get(reverse("backoffice:cs_orders"), {"q": old.reference.lower()})
        self.assertEqual(self.refs(response), [old.reference])

    def test_filters_by_kind_and_driver(self):
        pickup = self.draft(delivery_at=at(1), is_delivery=False, pickup_branch_id=str(self.bio.id))
        mine = self.draft(delivery_at=at(1), driver_id=str(self.navee.id))
        nobody = self.draft(delivery_at=at(1))
        url = reverse("backoffice:cs_orders")
        self.assertEqual(self.refs(self.client.get(url, {"kind": "pickup"})), [pickup.reference])
        self.assertEqual(self.refs(self.client.get(url, {"driver": str(self.navee.id)})), [mine.reference])
        self.assertEqual(self.refs(self.client.get(url, {"driver": "none"})), [nobody.reference])
        self.assertEqual(self.refs(self.client.get(url, {"driver": "junk"})), [])

    def test_filters_by_vehicle_and_source(self):
        # Owner, 2026-12-15: Bike/Car (deliveries only) and the order source.
        bike = self.draft(delivery_at=at(1), vehicle="bike")
        car = self.draft(delivery_at=at(1), vehicle="car")
        tiktok = self.draft(delivery_at=at(1), vehicle="car", source="tiktok_shop", chat_url="")
        pickup = self.draft(delivery_at=at(1), is_delivery=False, pickup_branch_id=str(self.bio.id))
        url = reverse("backoffice:cs_orders")
        self.assertEqual(sorted(self.refs(self.client.get(url, {"vehicle": "bike"}))), [bike.reference])
        self.assertEqual(sorted(self.refs(self.client.get(url, {"vehicle": "car"}))),
                         sorted([car.reference, tiktok.reference]))
        self.assertEqual(self.refs(self.client.get(url, {"source": "tiktok_shop"})), [tiktok.reference])
        self.assertEqual(self.refs(self.client.get(url, {"source": "tiktok_shop", "vehicle": "bike"})), [])
        self.assertIn(pickup.reference, self.refs(self.client.get(url, {"source": "line"})))
        # Unknown values are ignored, never an error.
        self.assertEqual(len(self.refs(self.client.get(url, {"vehicle": "boat", "source": "x"}))), 4)
        page = self.client.get(url, {"source": "tiktok_shop", "vehicle": "car"})
        self.assertContains(page, 'name="source" value="tiktok_shop"')      # kept for Export
        self.assertContains(page, 'name="vehicle" value="car"')

    def test_export_follows_the_vehicle_and_source_filters(self):
        from unittest import mock
        from bravepos import logistics_sheet
        car = cs_orders.place(self.draft(delivery_at=at(1), vehicle="car", payment_method="cash"), self.agent)
        cs_orders.place(self.draft(delivery_at=at(1), vehicle="bike", payment_method="cash"), self.agent)
        day = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()
        with mock.patch.object(logistics_sheet, "export", return_value=("https://sheet/#gid=1", "t", 1)) as export:
            self.client.post(reverse("backoffice:cs_orders_export_sheet"),
                             {"from": day, "to": day, "vehicle": "car", "source": "line"})
        orders, *_rest, label = export.call_args.args
        self.assertEqual(([o.reference for o in orders], label), ([car.reference], "Car · LINE"))

    def test_ticking_orders_gives_them_a_driver_and_goes_back(self):
        a, b = self.draft(delivery_at=at(1)), self.draft(delivery_at=at(1))
        back = reverse("backoffice:cs_orders") + "?status=draft"
        response = self.client.post(reverse("backoffice:cs_orders_assign_driver"),
                                    {"order": [str(a.id), str(b.id)], "driver": str(self.navee.id),
                                     "back": back})
        self.assertRedirects(response, back, fetch_redirect_response=False)
        self.assertEqual(CsOrder.objects.filter(driver=self.navee).count(), 2)

    def test_assigning_never_redirects_off_site(self):
        response = self.client.post(reverse("backoffice:cs_orders_assign_driver"),
                                    {"order": [str(self.draft().id)], "back": "https://evil.example/"})
        self.assertEqual(response["Location"], reverse("backoffice:cs_orders"))

    def test_assigning_nothing_ticked_says_so(self):
        response = self.client.post(reverse("backoffice:cs_orders_assign_driver"), {}, follow=True)
        self.assertContains(response, "Tick the orders to give a driver.")

    def test_drivers_are_added_edited_and_switched_off(self):
        response = self.client.post(reverse("backoffice:cs_driver_new"),
                                    {"name": "Inter Express", "phone": "021234567", "active": "on",
                                     "sort_order": "2"})
        self.assertRedirects(response, reverse("backoffice:cs_drivers"), fetch_redirect_response=False)
        driver = Driver.objects.get(name="Inter Express")
        self.client.post(reverse("backoffice:cs_driver_edit", args=[driver.id]),
                         {"name": "Inter Express", "sort_order": "2"})
        driver.refresh_from_db()
        self.assertFalse(driver.active)
        page = self.client.get(reverse("backoffice:cs_drivers"))
        self.assertContains(page, "Switched off")

    def test_a_duplicate_or_blank_driver_name_is_refused(self):
        response = self.client.post(reverse("backoffice:cs_driver_new"), {"name": "navee car"})
        self.assertContains(response, "There is already a driver called navee car.")
        response = self.client.post(reverse("backoffice:cs_driver_new"), {"name": "  "})
        self.assertContains(response, "The driver needs a name.")
        self.assertEqual(Driver.objects.count(), 1)

    def test_signed_out_is_sent_to_login(self):
        for name in ("cs_orders", "cs_drivers", "cs_driver_new"):
            self.assertEqual(Client().get(reverse(f"backoffice:{name}")).status_code, 302)


class LogisticsSummaryTests(CsOrderTestCase):
    """What Shopster's Google Calendar event showed logistics, on the orders
    list's "View summary" (owner, 2026-12-14)."""

    def test_a_delivery_reads_like_the_calendar_event(self):
        from decimal import Decimal
        from bravepos.gateways import get_shop_settings
        shop = get_shop_settings(); shop.tax_percent = Decimal("7"); shop.save()
        navee = Driver.objects.create(name="Navee Car")
        cs = cs_orders.place(self.draft(
            tags=["corporate"], source="corporate", chat_url="", vehicle="car", recipient_name="Nok",
            recipient_phone="0899999999", address_info="Floor 3", customer_note="Happy birthday",
            internal_note="Call first", driver_id=str(navee.id), payment_method="cash",
            tax_invoice={"name": "ACME Co", "tax_id": "0105560000000"}), self.agent)
        CsOrder.objects.filter(pk=cs.pk).update(channel_order_id="582731")
        cs.refresh_from_db()
        summary = cs_orders.logistics_summary(cs)
        self.assertEqual(summary["title"], f"(Corporate Order) (Navee Car) (Corporate) Nok #{cs.reference}")
        text = summary["text"]
        for expected in ("Address: 1 Silom Rd", f"Bill {cs.order.order_number}", "order number: #582731",
                         "Name: Khun Ploy", "Tax ID: 0105560000000", "Recipient Name: Nok Tel: 0899999999",
                         "• 1x - Forest Fairy Cake", "    + Congrats sign", "TOTAL PRODUCTS: 3",
                         "Address Info: Floor 3", "Map: https://www.google.com/maps/search/?api=1&query=13.720000,100.530000",
                         "Driver: Navee Car", "Comments:\nHappy birthday", "Internal note:\nCall first",
                         "Products Cost: ฿ 1,440", "Shipping Cost: ฿ 120", "Pre-VAT Total: ฿ 1,457.94",
                         "VAT: ฿ 102.06", "Total Cost: ฿ 1,560", "Payment: Cash, paid ฿ 1,560",
                         f"/backoffice/cs/take-order/{cs.id}"):
            self.assertIn(expected, text)

    def test_a_pickup_names_the_branch_and_no_driver(self):
        cs = self.draft(is_delivery=False, pickup_branch_id=str(self.bio.id))
        summary = cs_orders.logistics_summary(cs)
        self.assertTrue(summary["title"].endswith(f"Khun Ploy -- Pick up from BIO HOUSE #{cs.reference}"))
        self.assertNotIn("Driver:", summary["text"])
        self.assertNotIn("(Bike)", summary["title"])

    def test_cs_and_logistics_logins_can_open_it(self):
        from bravepos.tests.test_user_management_and_audit import make_user
        cs = self.draft()
        url = reverse("backoffice:cs_order_logistics_summary", args=[cs.id])
        for role in ("cs", "logistic"):
            client = Client()
            sign_in(client, make_user(username=f"u-{role}", email=f"{role}@example.com", role=role))
            response = client.get(url)
            self.assertEqual(response.status_code, 200, role)
            self.assertIn(cs.reference, response.json()["title"])
        page = Client()
        sign_in(page, self.agent)
        self.assertContains(page.get(reverse("backoffice:cs_orders"), {"to": "2099-01-01"}), "View summary")


class DeliveryStatusAndExcludeDriverTests(CsOrderTestCase):
    """Owner, 2026-12-15: a delivery's status on the road (On going → Picked
    up → Completed), set by logistics alone, separate from the order's status;
    a delivery-status filter, and a filter for every order but one driver's."""

    def setUp(self):
        super().setUp()
        from bravepos.tests.test_user_management_and_audit import make_user
        self.logistic = make_user(username="logi", email="logi@example.com", role="logistic")
        self.cs_user = make_user(username="csagent", email="cs@example.com", role="cs")
        self.packer = make_user(username="pk", email="pk@example.com", role="packer")
        self.navee = Driver.objects.create(name="Navee Car")
        self.client = Client()

    def as_user(self, user):
        self.client = Client()
        sign_in(self.client, user)

    def post_status(self, user, cs, value):
        self.as_user(user)
        return self.client.post(reverse("backoffice:cs_order_delivery_status", args=[cs.id]),
                                {"delivery_status": value})

    def test_logistics_sets_it_and_it_never_touches_the_order(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1)), self.agent)
        bill = cs.order.order_number
        response = self.post_status(self.logistic, cs, "picked_up")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["label"], "Picked up")
        cs.refresh_from_db()
        self.assertEqual((cs.delivery_status, cs.status, cs.order.order_number), ("picked_up", "placed", bill))
        self.assertEqual(cs.delivery_status_by, "Logi")
        self.assertIsNotNone(cs.delivery_status_at)
        self.assertIn("Delivery status: Picked up", cs_orders.logistics_summary(cs)["text"])
        self.post_status(self.logistic, cs, "")
        cs.refresh_from_db()
        self.assertEqual((cs.delivery_status, cs.delivery_status_at, cs.delivery_status_by), ("", None, ""))

    def test_cs_and_packers_cannot_set_it_and_see_no_menu(self):
        cs = self.draft(delivery_at=at(1))
        for user in (self.cs_user, self.packer):
            self.assertNotEqual(self.post_status(user, cs, "completed").status_code, 200)
            cs.refresh_from_db()
            self.assertEqual(cs.delivery_status, "")
            page = self.client.get(reverse("backoffice:cs_orders"))
            self.assertNotContains(page, 'class="dstatus-set"')
        self.as_user(self.logistic)
        self.assertContains(self.client.get(reverse("backoffice:cs_orders")), 'class="dstatus-set"')

    def test_pickups_cancelled_and_unknown_values_are_refused(self):
        pickup = self.draft(delivery_at=at(1), is_delivery=False, pickup_branch_id=str(self.bio.id))
        gone = cs_orders.cancel(self.draft(delivery_at=at(1)), self.agent)
        live = self.draft(delivery_at=at(1))
        for cs, value in ((pickup, "on_going"), (gone, "on_going"), (live, "lost")):
            self.assertEqual(self.post_status(self.logistic, cs, value).status_code, 400)
            cs.refresh_from_db()
            self.assertEqual(cs.delivery_status, "")

    def test_filters_by_delivery_status_and_not_this_driver(self):
        going = self.draft(delivery_at=at(1), driver_id=str(self.navee.id))
        cs_orders.set_delivery_status(going.id, "on_going", self.logistic)
        done = self.draft(delivery_at=at(1))
        cs_orders.set_delivery_status(done.id, "completed", self.logistic)
        unset = self.draft(delivery_at=at(1))
        pickup = self.draft(delivery_at=at(1), is_delivery=False, pickup_branch_id=str(self.bio.id))
        self.as_user(self.cs_user)
        url = reverse("backoffice:cs_orders")
        refs = lambda params: sorted(r["cs"].reference for r in self.client.get(url, params).context["rows"])
        self.assertEqual(refs({"dstatus": "on_going"}), [going.reference])
        self.assertEqual(refs({"dstatus": "completed"}), [done.reference])
        self.assertEqual(refs({"dstatus": "none"}), [unset.reference])
        self.assertEqual(refs({"xdriver": str(self.navee.id)}),
                         sorted([done.reference, unset.reference, pickup.reference]))
        self.assertEqual(len(refs({"dstatus": "junk", "xdriver": "junk"})), 4)
        page = self.client.get(url, {"dstatus": "on_going", "xdriver": str(self.navee.id)})
        self.assertContains(page, 'name="dstatus" value="on_going"')        # kept for Export
        self.assertContains(page, f'name="xdriver" value="{self.navee.id}"')

    def test_export_follows_them(self):
        from unittest import mock
        from bravepos import logistics_sheet
        other = Driver.objects.create(name="Inter Express")
        a = cs_orders.place(self.draft(delivery_at=at(1), driver_id=str(self.navee.id), payment_method="cash"), self.agent)
        b = cs_orders.place(self.draft(delivery_at=at(1), driver_id=str(other.id), payment_method="cash"), self.agent)
        cs_orders.set_delivery_status(b.id, "picked_up", self.logistic)
        cs_orders.place(self.draft(delivery_at=at(1), driver_id=str(other.id), payment_method="cash"), self.agent)
        day = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()
        self.as_user(self.logistic)
        with mock.patch.object(logistics_sheet, "export", return_value=("https://sheet/#gid=1", "t", 1)) as export:
            self.client.post(reverse("backoffice:cs_orders_export_sheet"),
                             {"from": day, "to": day, "xdriver": str(self.navee.id), "dstatus": "picked_up"})
        orders, *_rest, label = export.call_args.args
        self.assertEqual(([o.reference for o in orders], label),
                         ([b.reference], "Not Navee Car · Delivery status: Picked up"))
        self.assertNotIn(a.reference, [o.reference for o in orders])


class SummaryBoldCommentsTests(CsOrderTestCase):
    def test_the_comments_lines_are_marked_bold(self):
        # Owner, 2026-12-15: comments stand out in View summary, like the title.
        cs = self.draft(delivery_at=at(1), address="1 Sukhumvit\nSoi 2",
                        customer_note="#Mini Snowflake 10\n#Santa 10")
        data = cs_orders.logistics_summary(cs)
        lines = data["text"].split("\n")
        self.assertEqual([lines[i] for i in data["bold_lines"]], ["Comments:", "#Mini Snowflake 10", "#Santa 10"])
        self.assertEqual(cs_orders.logistics_summary(self.draft(customer_note=""))["bold_lines"], [])


class PackerReprintTests(CsOrderTestCase):
    """Owner, 2026-12-15: packers ask for a kitchen slip again from the orders list."""

    def setUp(self):
        super().setUp()
        from bravepos.tests.test_user_management_and_audit import make_user
        self.packer = make_user(username="pk", email="pk@example.com", role="packer")
        self.logistic = make_user(username="logi", email="logi@example.com", role="logistic")

    def as_user(self, user):
        self.client = Client()
        sign_in(self.client, user)

    def printed(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1), payment_method="cash"), self.agent)
        CsOrder.objects.filter(pk=cs.pk).update(printed_at=timezone.now())
        return CsOrder.objects.get(pk=cs.pk)

    def test_a_packer_reprints_a_printed_slip(self):
        cs = self.printed()
        self.as_user(self.packer)
        page = self.client.get(reverse("backoffice:cs_orders"))
        self.assertContains(page, 'class="btn btn-sm reprint-slip"')
        response = self.client.post(reverse("backoffice:cs_order_reprint_slip", args=[cs.id]))
        self.assertEqual(response.json(), {"ok": True, "reference": cs.reference})
        cs.refresh_from_db()
        self.assertTrue(cs.needs_reprint)
        self.assertIn(str(cs.id), [s["id"] for s in cs_orders.claim_due_slips(self.cs, "tablet")])
        self.assertContains(self.client.get(reverse("backoffice:cs_orders")), "Reprint slip waiting")

    def test_a_slip_not_printed_yet_is_refused(self):
        cs = cs_orders.place(self.draft(delivery_at=at(5), payment_method="cash"), self.agent)
        self.as_user(self.packer)
        self.assertNotContains(self.client.get(reverse("backoffice:cs_orders")), 'reprint-slip"')
        response = self.client.post(reverse("backoffice:cs_order_reprint_slip", args=[cs.id]))
        self.assertEqual(response.status_code, 400)
        cs.refresh_from_db()
        self.assertFalse(cs.needs_reprint)

    def test_logistics_cannot_reprint_from_the_list(self):
        cs = self.printed()
        self.as_user(self.logistic)
        self.assertNotContains(self.client.get(reverse("backoffice:cs_orders")), 'reprint-slip"')
        self.assertNotEqual(self.client.post(reverse("backoffice:cs_order_reprint_slip", args=[cs.id])).status_code, 200)
        cs.refresh_from_db()
        self.assertFalse(cs.needs_reprint)


class TemperatureControlledTests(CsOrderTestCase):
    """Owner, 2026-12-15: Shopster's manual delivery as a third vehicle."""

    def test_a_fixed_fee_and_no_lalamove_call(self):
        from unittest import mock
        from decimal import Decimal
        with mock.patch("bravepos.lalamove.quote", side_effect=AssertionError("no Lalamove call")):
            self.assertEqual(cs_orders.delivery_quote("13.7", "100.5", "temp"), {"quote": None, "fee": Decimal("250")})
            client = Client()
            sign_in(client, self.agent)
            response = client.post(reverse("backoffice:cs_delivery_quote"),
                                   data='{"lat": "13.7", "lng": "100.5", "vehicle": "temp"}', content_type="application/json")
        self.assertEqual(response.json(), {"quote": None, "fee": "250.00"})

    def test_it_is_saved_shown_and_filtered(self):
        temp = cs_orders.place(self.draft(delivery_at=at(1), vehicle="temp", delivery_fee="250", payment_method="cash"), self.agent)
        self.draft(delivery_at=at(1), vehicle="car")
        self.assertEqual(temp.get_vehicle_display(), "Temperature Controlled")
        self.assertIn("(Temperature Controlled)", cs_orders.logistics_summary(temp)["title"])
        client = Client()
        sign_in(client, self.agent)
        rows = client.get(reverse("backoffice:cs_orders"), {"vehicle": "temp"}).context["rows"]
        self.assertEqual([r["cs"].reference for r in rows], [temp.reference])


class OrderedDateTests(CsOrderTestCase):
    """When the order was taken: on the list (in place of the bill number)
    and in the take-order header.  An import shows Shopster's time, not the
    day it was imported."""
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)

    def test_list_shows_when_ordered_not_the_bill(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1)), self.agent)
        CsOrder.objects.filter(pk=cs.pk).update(created_at=at(-2, 14))
        page = self.client.get(reverse("backoffice:cs_orders"),
                               {"from": str(timezone.localdate()), "to": str(at(3).date())})
        self.assertContains(page, "Ordered " + timezone.localtime(at(-2, 14)).strftime("%-d %b 14:00"))
        self.assertNotContains(page, f"Bill {cs.order.order_number}")

    def test_imported_order_uses_shopsters_time(self):
        cs = self.draft(delivery_at=at(1))
        CsOrder.objects.filter(pk=cs.pk).update(shopster_order_id=31415, placed_at=at(-5, 9),
                                                created_at=at(0, 8))
        cs.refresh_from_db()
        self.assertEqual(cs.ordered_at, at(-5, 9))
        data = self.client.get(reverse("backoffice:cs_order_detail", args=[cs.id])).json()
        self.assertTrue(data["ordered_label"].endswith("09:00"))
        self.assertEqual(data["placed_label"], "")

    def test_header_has_created_and_placed(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1)), self.agent)
        data = self.client.get(reverse("backoffice:cs_order_detail", args=[cs.id])).json()
        self.assertTrue(data["ordered_label"])
        self.assertTrue(data["placed_label"])
        draft = self.draft(delivery_at=at(1))
        data = self.client.get(reverse("backoffice:cs_order_detail", args=[draft.id])).json()
        self.assertEqual(data["placed_label"], "")

    def test_ordered_filter_replaces_the_delivery_dates(self):
        url = reverse("backoffice:cs_orders")
        taken_today_far = self.draft(delivery_at=at(30))       # outside the default week
        taken_before = self.draft(delivery_at=at(1))
        CsOrder.objects.filter(pk=taken_before.pk).update(created_at=at(-3))
        imported = self.draft(delivery_at=at(2))
        # Imported today, but ordered on Shopster three days ago.
        CsOrder.objects.filter(pk=imported.pk).update(shopster_order_id=1, placed_at=at(-3, 9))
        today = str(timezone.localdate())
        refs = lambda r: sorted(x["cs"].reference for x in r.context["rows"])
        page = self.client.get(url, {"ofrom": today, "status": "all"})
        self.assertEqual(refs(page), [taken_today_far.reference])
        self.assertContains(page, "any delivery date")
        self.assertTrue(page.context["hide_dates"])
        earlier = str(at(-3).date())
        page = self.client.get(url, {"ofrom": earlier, "oto": earlier, "status": "all"})
        self.assertEqual(refs(page), sorted([taken_before.reference, imported.reference]))
        # Reversed ends are put right; junk is no filter at all.
        page = self.client.get(url, {"ofrom": today, "oto": earlier, "status": "all"})
        self.assertEqual(len(page.context["rows"]), 3)
        page = self.client.get(url, {"ofrom": "junk", "status": "all"})
        self.assertEqual(refs(page), sorted([taken_before.reference, imported.reference]))
        # Other filters still apply on top; a search wins over it.
        page = self.client.get(url, {"ofrom": today, "kind": "pickup", "status": "all"})
        self.assertEqual(refs(page), [])
        page = self.client.get(url, {"ofrom": today, "q": imported.reference, "status": "all"})
        self.assertEqual(refs(page), [imported.reference])
