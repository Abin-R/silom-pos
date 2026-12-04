"""Go-live import from Shopster (bravepos.shopster_import, manage.py shopster_cutover).

Shopster's tables are not in the test database, so the readers are replaced
by rows shaped like theirs.

Run:
    python manage.py test bravepos.tests.test_shopster_import --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.utils import timezone

from bravepos import cs_orders, shopster_import
from bravepos.models import ChannelListing, CsOrder, Driver, Order, Product
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import make_user

SHOPSTER_PRODUCTS = {
    30893: {"id": 30893, "name": "Red Velvet Cookie", "name_th": "", "price": Decimal("95"), "images": [], "category": "Cookies"},
    39622: {"id": 39622, "name": "POP POP Special Deal", "name_th": "ป๊อป", "price": Decimal("299"),
            "images": "[{'image': 'https://cdn.test/pop.jpg', 'video': ''}]", "category": "TikTok deals"},
    48000: {"id": 48000, "name": "Forest Fairy Cake", "name_th": "", "price": Decimal("1200"), "images": [], "category": ""},
}


def soon(days=2, hour=11):
    return timezone.make_aware(datetime.datetime.combine(timezone.localdate() + datetime.timedelta(days=days),
                                                         datetime.time(hour)))


def order_row(**over):
    row = {
        "id": 328785, "status": "p", "name": "Khun Ploy", "billing_phone": "+66812345678",
        "shipping_name": "Nok", "shipping_phone": "0898887777", "address": "1 Silom Rd", "address_info": "Lobby",
        "address_coord": '{"lat": 13.72, "lng": 100.53}', "delivery_datetime": soon(), "is_delivery": True,
        "transport": "car", "payment_method": "t", "order_source_id": 1600, "order_source_name": "",
        "order_source_url": "https://chat.rollingpinn.com/app/accounts/2/conversations/77", "note": "Happy birthday",
        "note_internal": "", "shipping_price": Decimal("120"), "total_price": Decimal("1300"),
        "additional_charges": Decimal("0"), "additional_charges_reason": "", "printed": False,
        "tiktok_shop_order_number": None, "created_at": timezone.now(), "transaction_datetime": timezone.now(),
        "cart_chat": [{"items": [{"id": "48000", "itemType": "product", "price": 1200, "quantity": 1},
                                 {"id": "30893", "itemType": "product", "price": 95, "quantity": 2}]}, {}],
        "driver": "Navee Car", "location": "Biohouse ชั้น 2B", "agent": "ploy@chat.test", "staff_username": "ploy",
        "tag_ids": [2, 1],
    }
    row.update(over)
    return row


class ShopsterTestCase(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.cookie.barcode = "30893"
        self.cookie.save()
        patches = [
            mock.patch("bravepos.shopster_import.read_products",
                       side_effect=lambda ids: {i: SHOPSTER_PRODUCTS[i] for i in ids if i in SHOPSTER_PRODUCTS}),
            mock.patch("bravepos.shopster_import.read_option_names", return_value={7: "1lb"}),
            mock.patch("bravepos.shopster_import.read_bundle_names", return_value={}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)


class DriverTests(ShopsterTestCase):
    def test_drivers_by_name_once(self):
        Driver.objects.create(name="Inter Express")
        report = shopster_import.import_drivers([{"name": "Inter Express", "phone": None},
                                                 {"name": "Navee Car", "phone": "0812345678"}])
        self.assertEqual(report, {"created": ["Navee Car"], "already there": ["Inter Express"]})
        self.assertEqual(Driver.objects.get(name="Navee Car").phone, "0812345678")


class TikTokTests(ShopsterTestCase):
    def skus(self):
        return [{"sku": "1001", "product_id": 30893, "options": [], "kind": "product"},
                {"sku": "1002", "product_id": 39622, "options": [], "kind": "product"},
                {"sku": "1003", "product_id": 48000, "options": ["1lb"], "kind": "variant"},
                {"sku": "1001", "product_id": 99999, "options": ["S", "Pink"], "kind": "variant"}]

    def test_skus_are_linked_and_shopster_only_products_made_as_they_are(self):
        report = shopster_import.import_tiktok(self.skus(), self.cs)
        self.assertEqual(report["products created"], ["POP POP Special Deal"])
        pop = Product.objects.get(branch=self.cs, name="POP POP Special Deal")
        self.assertEqual((pop.price, pop.barcode, pop.image_url, pop.active, pop.category.name),
                         (Decimal("299.00"), "39622", "https://cdn.test/pop.jpg", True, "TikTok deals"))
        # Every other branch has it, under Removed: no till sells it.
        self.assertFalse(Product.objects.get(branch=self.bio, name="POP POP Special Deal").active)
        links = {l.external_sku_id: (l.product.name, l.add_ons) for l in ChannelListing.objects.all()}
        self.assertEqual(links, {"1001": ("Red Velvet Cookie", []), "1002": ("POP POP Special Deal", []),
                                 "1003": ("Forest Fairy Cake", ["1lb"])})
        self.assertIn("SKU 1001 is on a product and on a variant", report["problems"][0])

    def test_running_it_again_changes_nothing(self):
        shopster_import.import_tiktok(self.skus(), self.cs)
        report = shopster_import.import_tiktok(self.skus(), self.cs)
        self.assertEqual((report["products created"], report["listings created"]), ([], []))
        self.assertEqual(ChannelListing.objects.count(), 3)


class OrderTests(ShopsterTestCase):
    def setUp(self):
        super().setUp()
        self.navee = Driver.objects.create(name="Navee Car")
        self.ploy = make_user(username="ploy", email="ploy@example.com", role="cs")
        self.ploy.chatwoot_email = "ploy@chat.test"
        self.ploy.save()

    def imported(self, **over):
        report = shopster_import.import_open_orders([order_row(**over)], self.cs)
        self.assertEqual(report["problems"], [])
        return CsOrder.objects.get(shopster_order_id=over.get("id", 328785))

    def test_an_open_order_is_placed_without_a_bravepos_sale(self):
        cs = self.imported()
        self.assertEqual((cs.status, cs.order_id), ("placed", None))
        self.assertFalse(Order.objects.exists())
        self.assertTrue(cs_orders.sale_elsewhere(cs))
        self.assertEqual([(l["name"], l["qty"], l["price"]) for l in cs.items],
                         [("Forest Fairy Cake", 1, "1200.00"), ("Red Velvet Cookie", 2, "95.00")])
        # 1200 + 190 + 120 delivery − 210 = 1300 paid.
        self.assertEqual((cs.delivery_fee, cs.extra_discount, cs.total, cs.paid_amount),
                         (Decimal("120.00"), Decimal("210.00"), Decimal("1300.00"), Decimal("1300.00")))
        self.assertEqual(cs.outstanding, Decimal("0"))
        self.assertEqual((cs.source, cs.tags, cs.payment_method, cs.vehicle), ("line", ["free"], "transfer", "car"))
        self.assertEqual((cs.driver, cs.created_by, cs.recipient_phone), (self.navee, self.ploy, "+66898887777"))
        self.assertEqual(cs.pickup_branch, self.bio)
        self.assertEqual((cs.lat, cs.lng), (Decimal("13.720000"), Decimal("100.530000")))
        self.assertIn("Imported from Shopster order #328785", cs.internal_note)

    def test_a_slip_shopster_printed_is_not_printed_again(self):
        printed = self.imported(id=1, printed=True, delivery_datetime=soon(days=1))
        waiting = self.imported(id=2, printed=False, delivery_datetime=soon(days=1))
        due = [s["reference"] for s in cs_orders.claim_due_slips(self.cs, "tablet")]
        self.assertEqual(due, [waiting.reference])
        self.assertIsNotNone(printed.printed_at)

    def test_a_tiktok_order_keeps_its_number_and_is_not_imported_twice(self):
        cs = self.imported(tiktok_shop_order_number="582731", order_source_id=1935)
        self.assertEqual((cs.channel_order_id, cs.source), ("582731", "tiktok_shop"))
        again = shopster_import.import_open_orders([order_row(tiktok_shop_order_number="582731")], self.cs)
        self.assertEqual(again["already there"], [328785])
        self.assertEqual(CsOrder.objects.count(), 1)

    def test_details_can_change_but_not_the_bill(self):
        cs = self.imported()
        cs = cs_orders.edit_placed(cs, {"address": "2 Sathorn Rd", "driver_id": None}, self.agent)
        self.assertEqual((cs.address, cs.driver), ("2 Sathorn Rd", None))
        self.assertFalse(Order.objects.exists())
        with self.assertRaisesMessage(cs_orders.CsOrderError, "was paid in Shopster"):
            cs_orders.edit_placed(cs, {"items": [{"product_id": str(self.cookie.id), "qty": 1}]}, self.agent)

    def test_cancelling_one_rings_nothing_back(self):
        cs = cs_orders.cancel(self.imported(), self.agent)
        self.assertEqual(cs.status, "cancelled")
        self.assertFalse(Order.objects.exists())

    def test_shopsters_own_page_links_are_dropped_and_source_names_kept(self):
        cs = self.imported(order_source_id=1604, order_source_name="NAMTAN (Silom Addict)",
                           order_source_url="https://shopster.ai/en/app/orders/take-order/?x=1")
        self.assertEqual((cs.source, cs.source_name, cs.chat_url), ("shop", "NAMTAN (Silom Addict)", ""))

    def test_an_unknown_product_still_shows_by_its_shopster_name(self):
        cs = self.imported(cart_chat=[{"items": [{"id": "77777", "itemType": "product", "price": 100, "quantity": 1}]}])
        self.assertEqual((cs.items[0]["product_id"], cs.items[0]["name"]), (None, "Shopster product 77777"))


class CommandTests(ShopsterTestCase):
    def run_cmd(self, *args):
        out = StringIO()
        with mock.patch("bravepos.shopster_import.read_drivers", return_value=[{"name": "Inter Express", "phone": ""}]), \
                mock.patch("bravepos.shopster_import.read_tiktok_skus", return_value=[]), \
                mock.patch("bravepos.shopster_import.read_open_orders", return_value=[order_row()]):
            call_command("shopster_cutover", *args, stdout=out)
        return out.getvalue()

    def test_a_dry_run_saves_nothing(self):
        out = self.run_cmd("all")
        self.assertIn("Dry run", out)
        self.assertIn("created: 1", out)
        self.assertFalse(Driver.objects.exists())
        self.assertFalse(CsOrder.objects.exists())

    def test_apply_saves(self):
        self.run_cmd("all", "--apply")
        self.assertTrue(Driver.objects.filter(name="Inter Express").exists())
        self.assertEqual(CsOrder.objects.get().shopster_order_id, 328785)
