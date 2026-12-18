"""The logistics sheet: CS orders as a new tab of "Schedule Delivery Man",
in the layout the calendar add-on made (bravepos.logistics_sheet).

Run:
    python manage.py test bravepos.tests.test_cs_logistics_sheet --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from unittest import mock

from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from bravepos import cs_orders, logistics_sheet
from bravepos.gateways import get_shop_settings
from bravepos.models import CsOrder, Driver
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import make_user, sign_in


def at(days, hour):
    day = timezone.localdate() + datetime.timedelta(days=days)
    return timezone.make_aware(datetime.datetime.combine(day, datetime.time(hour)))


class SheetTestCase(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        shop = get_shop_settings(); shop.tax_percent = Decimal("7"); shop.save()
        self.navee = Driver.objects.create(name="Manual Delivery")


class LayoutTests(SheetTestCase):
    def test_the_tab_reads_like_the_calendar_add_ons(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1, 10), driver_id=str(self.navee.id),
                                        address_info="Floor 3", payment_method="cash"), self.agent)
        day = timezone.localdate() + datetime.timedelta(days=1)
        title, values = logistics_sheet.build([cs], day, day, "Manual Delivery")
        self.assertEqual(title, f"BravePOS {day:%d-%m-%Y} Manual Delivery")
        self.assertEqual(values[0], ["FILTERED PERIOD:", f"FROM {day:%d/%m/%Y} TO {day:%d/%m/%Y}", "", "SUM DURATION", 1])
        self.assertEqual(values[1], ["FILTERED TEXT:", "Manual Delivery"])
        self.assertEqual(values[2], ["CALENDAR", "BravePOS CS"])
        self.assertEqual(values[3], logistics_sheet.COLUMNS)
        r = dict(zip(logistics_sheet.COLUMNS, values[4]))
        self.assertEqual((r["START"], r["END"], r["DURATION"]),
                         (f"{day:%d/%m/%Y} 10:00:00", f"{day:%d/%m/%Y} 11:00:00", 1))
        self.assertEqual(r["DESCRIPTION"], f"(LINE) (Manual Delivery) Khun Ploy #{cs.reference}")
        self.assertIn("TOTAL PRODUCTS: 3", r["NOTES"])
        self.assertEqual((r["LOCATION"], r["ที่อยู่"]), ("1 Silom Rd", "Floor 3"))
        self.assertEqual((r["tiktok ID"], r["order id"]), ("null", cs.reference))
        self.assertEqual((r["ชื่อ"], r["เบอร์โทร"], r["จำนวน"]), ("Khun Ploy", "+66812345678", 3))
        self.assertEqual(r["products"], "1x Forest Fairy Cake (Congrats sign), 2x Red Velvet Cookie")
        self.assertEqual((r["ราคา"], r["ค่าส่ง"], r["vat"], r["ยอดชำระ"]), (1440, 120, 102.06, 1560))
        self.assertTrue(r["internal_url"].endswith(f"/backoffice/cs/take-order/{cs.id}"))
        self.assertEqual((logistics_sheet.COLUMNS[-1], r["Customer note"]), ("Customer note", ""))

    def test_the_customer_note_is_the_last_column(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1, 10), payment_method="cash",
                                        customer_note="Happy birthday Nok\nNo nuts"), self.agent)
        r = logistics_sheet.row(cs, "https://pos.test")
        self.assertEqual(len(r), len(logistics_sheet.COLUMNS))
        self.assertEqual(r[-1], "Happy birthday Nok\nNo nuts")

    def test_a_pickup_and_an_imported_order(self):
        cs = cs_orders.place(self.draft(is_delivery=False, pickup_branch_id=str(self.bio.id),
                                        delivery_at=at(1, 9), payment_method="cash"), self.agent)
        cs.shopster_order_id, cs.channel_order_id = 329586, "582731"
        cs.save()
        r = dict(zip(logistics_sheet.COLUMNS, logistics_sheet.row(cs, "https://pos.test")))
        self.assertEqual((r["LOCATION"], r["order id"], r["tiktok ID"]),
                         ("Pick up from BIO HOUSE", cs.reference, "582731"))
        self.assertIn("Shopster #329586", r["NOTES"])
        self.assertEqual(r["ที่อยู่"], "")

    def test_delivery_info_only_never_the_address_twice(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1, 10), payment_method="cash"), self.agent)
        r = dict(zip(logistics_sheet.COLUMNS, logistics_sheet.row(cs, "https://pos.test")))
        self.assertEqual((r["LOCATION"], r["ที่อยู่"]), ("1 Silom Rd", ""))


def fake_google(existing=("TESTING DO NOT DELETE",)):
    session = mock.Mock()
    session.get.return_value.json.return_value = {"sheets": [{"properties": {"title": t}} for t in existing]}
    session.post.return_value.json.return_value = {"replies": [{"addSheet": {"properties": {"sheetId": 4242}}}]}
    return session


@override_settings(LOGISTICS_SHEET_ID="sheet-1")
class ExportTests(SheetTestCase):
    def test_a_new_tab_is_added_and_filled_and_its_link_returned(self):
        cs = cs_orders.place(self.draft(delivery_at=at(1, 10), payment_method="cash"), self.agent)
        day = timezone.localdate() + datetime.timedelta(days=1)
        session = fake_google(existing=(f"BravePOS {day:%d-%m-%Y}",))
        with mock.patch.object(logistics_sheet, "_session", return_value=session):
            url, name, count = logistics_sheet.export([cs], day, day)
        self.assertEqual((url, name, count),
                         ("https://docs.google.com/spreadsheets/d/sheet-1/edit#gid=4242", f"BravePOS {day:%d-%m-%Y} (2)", 1))
        added = session.post.call_args_list[0].kwargs["json"]["requests"][0]["addSheet"]["properties"]
        self.assertEqual(added["title"], name)
        self.assertEqual(session.put.call_args.kwargs["json"]["values"][3], logistics_sheet.COLUMNS)
        # NOTES clipped and the order rows one line high, like the add-on's.
        clip, height = session.post.call_args_list[-1].kwargs["json"]["requests"]
        self.assertEqual(clip["repeatCell"]["cell"]["userEnteredFormat"]["wrapStrategy"], "CLIP")
        self.assertEqual(clip["repeatCell"]["range"]["startColumnIndex"], logistics_sheet.COLUMNS.index("NOTES"))
        self.assertEqual((height["updateDimensionProperties"]["range"]["startIndex"],
                          height["updateDimensionProperties"]["range"]["endIndex"],
                          height["updateDimensionProperties"]["properties"]["pixelSize"]), (4, 5, 21))

    def test_the_button_sends_the_lists_filters_and_opens_the_sheet(self):
        mine = cs_orders.place(self.draft(delivery_at=at(1, 10), driver_id=str(self.navee.id),
                                          payment_method="cash"), self.agent)
        cs_orders.place(self.draft(delivery_at=at(1, 11), payment_method="cash"), self.agent)   # no driver
        self.draft(delivery_at=at(1, 12), driver_id=str(self.navee.id))                          # a draft
        client = Client()
        sign_in(client, make_user(username="logi", email="logi@example.com", role="logistic"))
        day = (timezone.localdate() + datetime.timedelta(days=1)).isoformat()
        with mock.patch.object(logistics_sheet, "export", return_value=("https://sheet/#gid=1", "t", 1)) as export:
            response = client.post(reverse("backoffice:cs_orders_export_sheet"),
                                   {"from": day, "to": day, "driver": str(self.navee.id)})
        self.assertRedirects(response, "https://sheet/#gid=1", fetch_redirect_response=False)
        orders, *_rest, label = export.call_args.args
        self.assertEqual(([o.reference for o in orders], label), ([mine.reference], "Manual Delivery"))

    def test_the_ordered_filter_reaches_the_sheet(self):
        """Ordered today, any delivery date: the sheet holds those, its
        period is their delivery days and its filter text the ordered day."""
        near = cs_orders.place(self.draft(delivery_at=at(1, 10), payment_method="cash"), self.agent)
        far = cs_orders.place(self.draft(delivery_at=at(30, 10), payment_method="cash"), self.agent)
        old = cs_orders.place(self.draft(delivery_at=at(2, 10), payment_method="cash"), self.agent)
        CsOrder.objects.filter(pk=old.pk).update(created_at=at(-4, 10))
        client = Client()
        sign_in(client, make_user(username="logi2", email="logi2@example.com", role="logistic"))
        today = timezone.localdate()
        with mock.patch.object(logistics_sheet, "export", return_value=("https://sheet/#gid=1", "t", 2)) as export:
            client.post(reverse("backoffice:cs_orders_export_sheet"),
                        {"from": today.isoformat(), "to": today.isoformat(), "ofrom": today.isoformat()})
        orders, dfrom, dto, label = export.call_args.args
        self.assertEqual([o.reference for o in orders], [near.reference, far.reference])
        self.assertEqual((dfrom, dto), (at(1, 10).date(), at(30, 10).date()))
        self.assertEqual(label, f"Ordered {today:%d/%m/%Y}")
        page = client.get(reverse("backoffice:cs_orders"), {"ofrom": today.isoformat()})
        self.assertContains(page, 'name="ofrom" value="' + today.isoformat())

    def test_not_set_up_says_so(self):
        client = Client()
        sign_in(client, self.agent)
        with override_settings(GOOGLE_SERVICE_ACCOUNT_FILE=""):
            response = client.post(reverse("backoffice:cs_orders_export_sheet"), {})
        self.assertContains(response, "not set up", status_code=502)
