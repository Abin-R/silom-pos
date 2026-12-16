"""TikTok Shop orders imported as CS orders (bravepos.cs_imports) and the
endpoints shopify_django_app calls.

Run:
    python manage.py test bravepos.tests.test_cs_imports --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import os
from decimal import Decimal
from unittest import mock

from django.utils import timezone

from bravepos import cs_imports, cs_peak
from bravepos.models import AddOn, Branch, ChannelListing, CsOrder, Driver, Order, Product
from bravepos.tests.test_cs_orders import CsOrderTestCase

KEY = {"CS_IMPORT_API_KEY": "secret"}


def tiktok(**over):
    data = {
        "order_id": "582731",
        "paid_at": "2026-12-04T10:15:00+07:00",
        "buyer": "ploy.bakes", "recipient": "Ploy S.", "phone": "(+66)812345678",
        "address": "1 Silom Rd, Bang Rak, Bangkok, 10500, Thailand", "address_info": "Condo lobby",
        "buyer_message": "Please call", "shipping_fee": "40.00", "platform_discount": "10.00",
        "total": "210.00",
        "items": [{"sku_id": "1732", "seller_sku": "p_30893", "name": "Red Velvet Cookie : คุ้กกี้",
                   "qty": 2, "unit_price": "95.00", "seller_discount": "10.00"}],
    }
    data.update(over)
    return data


class ImportTestCase(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.cookie.barcode = "30893"          # its Shopster ID = instamator product 30893
        self.cookie.save()
        self.inter = Driver.objects.create(name="Inter Express")


class ImportTests(ImportTestCase):
    def test_a_tiktok_order_is_placed_at_tiktoks_prices(self):
        cs, created = cs_imports.import_tiktok_order(tiktok())
        self.assertTrue(created)
        self.assertEqual((cs.status, cs.source, cs.channel_order_id), ("placed", "tiktok_shop", "582731"))
        self.assertEqual(cs.items[0]["product_id"], str(self.cookie.id))
        # 2 × 95 + 40 shipping − 20 discounts = 210, what the buyer paid.
        self.assertEqual((cs.delivery_fee, cs.extra_discount, cs.total), (Decimal("40.00"), Decimal("20.00"), Decimal("210.00")))
        self.assertEqual(cs.order.total, Decimal("210.00"))
        self.assertEqual(cs.order.source, "cs")
        self.assertEqual(cs.driver, self.inter)
        self.assertEqual(cs.phone, "+66812345678")
        self.assertEqual(timezone.localtime(cs.delivery_at).strftime("%Y-%m-%d %H:%M"), "2026-12-06 07:00")
        self.assertEqual(cs.customer_note, "Please call")
        self.assertEqual(cs_peak.channel_for(cs), "tiktok_shop")

    def test_outside_bangkok_is_temperature_controlled_as_in_shopster(self):
        # Owner, 2026-12-15: Shopster's Bangkok postcodes go by bike; any
        # other was its manual delivery, now Temperature Controlled.  The fee
        # stays TikTok's shipping fee.
        bkk, _ = cs_imports.import_tiktok_order(tiktok())
        cm, _ = cs_imports.import_tiktok_order(tiktok(
            order_id="582732", address="99/1 Nimman Rd , Mueang Chiang Mai, Chiang Mai, 50200, Thailand"))
        self.assertEqual((bkk.vehicle, cm.vehicle), ("bike", "temp"))
        self.assertEqual(cm.delivery_fee, Decimal("40.00"))
        self.assertEqual(cs_imports._postcode("Soi 12345, Bang Rak, Bangkok, 10500, Thailand"), "10500")
        self.assertEqual(cs_imports._vehicle("no postcode here"), "temp")

    def test_tiktoks_trunk_zero_is_dropped(self):
        # Owner, 2026-12-16: TikTok sends (+66)0812345678; +660… is never a number.
        cs, _ = cs_imports.import_tiktok_order(tiktok(phone="(+66)0812345678"))
        self.assertEqual((cs.phone, cs.recipient_phone), ("+66812345678", "+66812345678"))

    def test_sending_it_twice_imports_it_once(self):
        first, _ = cs_imports.import_tiktok_order(tiktok())
        again, created = cs_imports.import_tiktok_order(tiktok())
        self.assertFalse(created)
        self.assertEqual(again.pk, first.pk)
        self.assertEqual(Order.objects.count(), 1)

    def test_the_seller_sku_beats_instamators_test_variant_mixup(self):
        # The SKU id is not on any listing; the seller SKU p_30893 names the product.
        cs, _ = cs_imports.import_tiktok_order(tiktok())
        self.assertEqual(cs.items[0]["name"], "Red Velvet Cookie")

    def test_a_listing_wins_and_brings_its_add_ons(self):
        size = AddOn.objects.create(branch=self.cs, name="1lb", price=Decimal("300"))
        ChannelListing.objects.create(channel="tiktok", product=self.cake, status="done",
                                      external_sku_id="9001", add_ons=["1lb"], source="imported")
        cs, _ = cs_imports.import_tiktok_order(tiktok(total="1200.00", shipping_fee="0", items=[
            {"sku_id": "9001", "seller_sku": "pv_48644", "name": "Cake 1lb", "qty": 1, "unit_price": "1200.00"}]))
        self.assertEqual(cs.items[0]["product_id"], str(self.cake.id))
        self.assertEqual(cs.items[0]["add_ons"], [{"add_on_id": str(size.id), "name": "1lb", "price": "0.00", "qty": 1}])
        self.assertEqual(cs.total, Decimal("1200.00"))

    def test_a_product_bravepos_pushed_is_found_by_its_sku(self):
        ChannelListing.objects.create(channel="tiktok", product=self.cake, status="done", external_sku_id="1732")
        cs, _ = cs_imports.import_tiktok_order(tiktok(total="1240.00", items=[
            {"sku_id": "1732", "seller_sku": "Forest Fairy Cake", "name": "x", "qty": 1, "unit_price": "1200.00"}]))
        self.assertEqual(cs.items[0]["product_id"], str(self.cake.id))

    def test_an_unknown_product_is_refused_naming_it(self):
        with self.assertRaisesMessage(cs_imports.ImportRefused, "No BravePOS product for “Mystery box”"):
            cs_imports.import_tiktok_order(tiktok(items=[
                {"sku_id": "1", "seller_sku": "p_1", "name": "Mystery box", "qty": 1, "unit_price": "100"}]))
        self.assertFalse(CsOrder.objects.exists())

    def test_it_earns_no_crm_points(self):
        with mock.patch("bravepos.loyalty.record_sale") as record, self.captureOnCommitCallbacks(execute=True):
            cs_imports.import_tiktok_order(tiktok())
        record.assert_not_called()

    def test_cancelling_voids_the_sale_and_an_unknown_order_says_so(self):
        cs, _ = cs_imports.import_tiktok_order(tiktok())
        cancelled = cs_imports.cancel_tiktok_order("582731")
        self.assertEqual(cancelled.status, "cancelled")
        self.assertEqual(Order.objects.get(pk=cs.order_id).status, "cancel")
        self.assertIsNone(cs_imports.cancel_tiktok_order("nope"))


@mock.patch.dict(os.environ, KEY)
class EndpointTests(ImportTestCase):
    def post(self, path, body, key="secret"):
        return self.client.post(path, body, content_type="application/json", HTTP_X_API_KEY=key)

    def test_import_then_again_then_cancel(self):
        first = self.post("/api/cs/tiktok-orders", tiktok())
        self.assertEqual(first.status_code, 201, first.content)
        self.assertTrue(first.json()["created"])
        again = self.post("/api/cs/tiktok-orders", tiktok())
        self.assertEqual((again.status_code, again.json()["created"]), (200, False))
        cancel = self.post("/api/cs/tiktok-orders/582731/cancel", {})
        self.assertEqual(cancel.json()["status"], "cancelled")
        self.assertEqual(self.post("/api/cs/tiktok-orders/999/cancel", {}).status_code, 404)

    def test_a_dry_run_says_what_would_happen_and_saves_nothing(self):
        response = self.post("/api/cs/tiktok-orders", tiktok(dry_run=True))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body["dry_run"], body["created"], body["total"]), (True, True, "210.00"))
        self.assertEqual(body["lines"][0]["name"], "Red Velvet Cookie")
        self.assertFalse(CsOrder.objects.exists())
        self.assertFalse(Order.objects.exists())
        refused = self.post("/api/cs/tiktok-orders", tiktok(dry_run=True, items=[
            {"sku_id": "1", "seller_sku": "p_1", "name": "Mystery box", "qty": 1, "unit_price": "100"}]))
        self.assertEqual(refused.status_code, 400)
        self.assertIn("Mystery box", refused.json()["detail"])

    def test_a_refusal_is_a_400_with_the_reason(self):
        response = self.post("/api/cs/tiktok-orders", tiktok(items=[]))
        self.assertEqual((response.status_code, response.json()["detail"]), (400, "The order has no items."))

    def test_a_wrong_key_is_refused(self):
        self.assertEqual(self.post("/api/cs/tiktok-orders", tiktok(), key="nope").status_code, 401)

    def test_no_key_configured_is_503(self):
        with mock.patch.dict(os.environ, {"CS_IMPORT_API_KEY": ""}):
            self.assertEqual(self.post("/api/cs/tiktok-orders", tiktok()).status_code, 503)
