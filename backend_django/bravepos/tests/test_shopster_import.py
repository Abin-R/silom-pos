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
from bravepos.models import AddOnCategory, ChannelListing, CsOrder, Driver, Order, Product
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
        "tag_ids": [2, 1], "peak_response": {}, "reggu_response": {},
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
            mock.patch("bravepos.shopster_import.read_extra_option_labels",
                       return_value={7397: "Flavor 2: Strawberry Kiss"}),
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


def group(gid, name, options, kind="s", extra=False, mandatory=False):
    return {"id": gid, "product_id": 0, "name_en": name, "name_th": "", "type": kind,
            "is_mandatory": mandatory, "is_extra_field": extra,
            "options": [{"id": oid, "variant_id": gid, "name_en": n, "name_th": "", "additional_price": p}
                        for oid, n, p in options]}


# QUEEN B in Shopster: Size × Colour (price by size only), an extra flavour,
# notes and a reference file; plus a Grab-only size that is not carried over.
QUEEN_B = {
    "groups": [
        group(1, "Size", [(11, "0.75lb", 0), (12, "1.5lb", 0), (13, "Size GRAB - 0.6LB", 0)]),
        group(2, "Color", [(21, "Pink", 0), (22, "Blue", 0)], kind="c"),
        group(3, "Flavor 2", [(31, "Red Velvet", 0)], extra=True),
        group(4, "Add Ons", [(41, "Crown", 200), (42, "Card", 0)], kind="q", extra=True),
        group(5, "Customizations desc", [], kind="n", extra=True),
        group(6, "Reference File", [], kind="f", extra=True),
    ],
    "combos": [{"price": 1550, "option_ids": [11, 21]}, {"price": 1550, "option_ids": [11, 22]},
               {"price": 2750, "option_ids": [12, 21]}, {"price": 2750, "option_ids": [12, 22]},
               {"price": 1490, "option_ids": [13, 21]}],
}


class ProductTests(ShopsterTestCase):
    """Products CS sold since 1 Nov or has still to deliver (owner, 2026-12-09)."""

    def run_import(self, ids, variants):
        products = {30892: {"id": 30892, "name": "QUEEN B", "name_th": "", "price": 1450, "images": "[]",
                            "category": "Character cakes"},
                    50001: {"id": 50001, "name": "Party Gems Cake (1lb)", "name_th": "", "price": 990,
                            "images": "[]", "category": "Cakes"},
                    48000: SHOPSTER_PRODUCTS[48000]}
        with mock.patch("bravepos.shopster_import.read_products",
                        side_effect=lambda wanted: {i: products[i] for i in wanted if i in products}), \
                mock.patch("bravepos.shopster_import.read_variants",
                           side_effect=lambda wanted: {i: variants.get(i, {"groups": [], "combos": []})
                                                       for i in wanted}):
            return shopster_import.import_products(ids, self.cs)

    def test_variants_become_a_priced_pick_and_optional_extras(self):
        base, groups, problems = shopster_import.plan_variants(QUEEN_B)
        self.assertEqual(base, Decimal("1550.00"))          # the cheapest, Grab-only size left out
        self.assertEqual([(g["name"], g["min"], g["max"]) for g in groups],
                         [("Size", 1, 1), ("Color", 1, 1), ("Flavor 2", 0, 1), ("Add Ons", 0, 0)])
        self.assertEqual(groups[0]["options"], [("0.75lb", "", Decimal("0")), ("1.5lb", "", Decimal("1200"))])
        self.assertEqual(groups[3]["options"][0], ("Crown", "", Decimal("200.00")))
        self.assertEqual(problems, [])

    def test_a_missing_product_is_made_at_the_cs_branch_and_removed_elsewhere(self):
        report = self.run_import([30892, 50001], {30892: QUEEN_B})
        self.assertEqual(sorted(report["products created"]), ["Party Gems Cake (1lb)", "QUEEN B"])
        queen = Product.objects.get(branch=self.cs, name="QUEEN B")
        self.assertEqual((queen.price, queen.active), (Decimal("1550.00"), True))
        self.assertFalse(Product.objects.get(branch=self.bio, name="QUEEN B").active)
        self.assertFalse(Product.objects.get(branch=self.other, name="Party Gems Cake (1lb)").active)
        size = AddOnCategory.objects.get(branch=self.cs, name="Size", products=queen)
        self.assertEqual(sorted((a.name, a.price) for a in size.add_ons.all()),
                         [("0.75lb", Decimal("0.00")), ("1.5lb", Decimal("1200.00"))])
        # Only the CS branch's copy has the add-ons.
        self.assertFalse(AddOnCategory.objects.exclude(branch=self.cs).exists())

    def test_the_shops_get_a_removed_copy_while_the_cs_branch_is_still_a_test_branch(self):
        self.cs.is_test = True
        self.cs.save()
        self.run_import([50001], {})
        self.assertFalse(Product.objects.get(branch=self.bio, name="Party Gems Cake (1lb)").active)
        self.assertFalse(Product.objects.get(branch=self.other, name="Party Gems Cake (1lb)").active)

    def test_one_already_there_gets_its_add_ons_once_and_keeps_its_price(self):
        report = self.run_import([48000], {48000: QUEEN_B})
        self.assertEqual(report["already there"], ["Forest Fairy Cake"])
        cake = Product.objects.get(branch=self.cs, name="Forest Fairy Cake")
        self.assertEqual(cake.price, Decimal("1200.00"))
        self.assertIn("differs from Shopster's cheapest variant", report["problems"][0])
        again = self.run_import([48000], {48000: QUEEN_B})
        self.assertEqual(again["add-ons added"], [])
        self.assertEqual(AddOnCategory.objects.filter(products=cake).count(), 4)

    def test_prices_that_are_not_one_amount_per_option_are_reported(self):
        odd = {"groups": QUEEN_B["groups"][:2],
               "combos": [{"price": 1550, "option_ids": [11, 21]}, {"price": 1600, "option_ids": [11, 22]},
                          {"price": 2750, "option_ids": [12, 21]}, {"price": 2750, "option_ids": [12, 22]}]}
        _base, _groups, problems = shopster_import.plan_variants(odd)
        self.assertTrue(problems)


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

    def test_lines_taken_off_in_shopster_are_not_imported(self):
        # Owner, 2026-12-15: Shopster keeps a removed line in its cart with
        # quantity 0; it was coming over as quantity 1, balanced by a fake
        # discount.  1200 + 120 delivery = 1320 paid: no discount at all.
        cs = self.imported(total_price=Decimal("1320"), cart_chat=[{"items": [
            {"id": "48000", "itemType": "product", "price": 1200, "quantity": 1},
            {"id": "30893", "itemType": "product", "price": 95, "quantity": 0}]}, {}])
        self.assertEqual([(l["name"], l["qty"]) for l in cs.items], [("Forest Fairy Cake", 1)])
        self.assertEqual((cs.extra_discount, cs.extra_charge, cs.total), (Decimal("0.00"), Decimal("0.00"), Decimal("1320.00")))

    def test_shopsters_extra_options_come_over_as_its_slip_printed_them(self):
        cs = self.imported(cart_chat=[{"items": [
            {"id": "48000", "itemType": "product", "price": 1200, "quantity": 1,
             "productVariant": {"variants": [7]}, "extraVariantOptions": [7397]},
            {"id": "30893", "itemType": "product", "price": 95, "quantity": 2}]}, {}])
        self.assertEqual([a["name"] for a in cs.items[0]["add_ons"]], ["1lb", "Flavor 2: Strawberry Kiss"])
        self.assertIn("  --- Flavor 2: Strawberry Kiss", cs_orders.slip_lines(cs))

    def test_a_slip_shopster_printed_is_not_printed_again(self):
        printed = self.imported(id=1, printed=True, delivery_datetime=soon(days=1))
        waiting = self.imported(id=2, printed=False, delivery_datetime=soon(days=1))
        due = [s["reference"] for s in cs_orders.claim_due_slips(self.cs, "tablet")]
        self.assertEqual(due, [waiting.reference])
        self.assertIsNotNone(printed.printed_at)

    @mock.patch("bravepos.crm.void_order")
    @mock.patch("bravepos.peak.void_receipt")
    def test_editing_or_cancelling_one_shopster_printed_prints_again(self, void_receipt, void_order):
        detail = self.imported(id=1, printed=True, delivery_datetime=soon(days=1))
        bill = self.imported(id=2, printed=True, delivery_datetime=soon(days=1),
                             peak_response={"receipt": {"code": "RT-2"}})
        gone = self.imported(id=3, printed=True, delivery_datetime=soon(days=1))
        self.assertEqual(cs_orders.claim_due_slips(self.cs, "tablet"), [])
        cs_orders.edit_placed(detail, {"customer_note": "No nuts"}, self.agent)
        cs_orders.edit_placed(bill, {"items": [{"product_id": str(self.cookie.id), "qty": 3}]}, self.agent)
        cs_orders.cancel(gone, self.agent)
        slips = {s["reference"]: s["kind"] for s in cs_orders.claim_due_slips(self.cs, "tablet")}
        self.assertEqual(slips, {detail.reference: "reprint", bill.reference: "reprint", gone.reference: "cancelled"})

    def test_a_tiktok_order_keeps_its_number_and_is_not_imported_twice(self):
        cs = self.imported(tiktok_shop_order_number="582731", order_source_id=1935)
        self.assertEqual((cs.channel_order_id, cs.source), ("582731", "tiktok_shop"))
        again = shopster_import.import_open_orders([order_row(tiktok_shop_order_number="582731")], self.cs)
        self.assertEqual(again["already there"], [328785])
        self.assertEqual(CsOrder.objects.count(), 1)

    def test_shopsters_billing_is_kept_with_the_order(self):
        cs = self.imported(peak_response={"receipt": {"id": "r1", "code": "RT-1001"}},
                           reggu_response={"order_id": 555, "system": "crm"})
        self.assertEqual(cs.shopster_billing, {"peak_receipt_code": "RT-1001", "crm_order_id": 555})
        reggu = self.imported(id=2, reggu_response={"order_id": 9, "ok": True})          # a Reggu payload, not ours
        self.assertEqual(reggu.shopster_billing, {})
        odd = self.imported(id=3, peak_response={"queue": "q1"})
        self.assertEqual(odd.shopster_billing, {"unknown": True})
        no_receipt = self.imported(id=4, peak_response={"queue": "q1"}, tag_ids=[9])
        self.assertEqual(no_receipt.shopster_billing, {})

    def billed(self):
        return self.imported(peak_response={"receipt": {"id": "r1", "code": "RT-1001"}},
                             reggu_response={"order_id": 555, "system": "crm"})

    @mock.patch("bravepos.crm.void_order")
    @mock.patch("bravepos.peak.void_receipt")
    def test_changing_delivery_details_keeps_shopsters_bill(self, void_receipt, void_order):
        cs = cs_orders.edit_placed(self.billed(), {"address": "2 Sathorn Rd", "driver_id": None}, self.agent)
        self.assertEqual((cs.address, cs.driver), ("2 Sathorn Rd", None))
        void_receipt.assert_not_called()
        void_order.assert_not_called()
        self.assertFalse(Order.objects.exists())
        self.assertTrue(cs_orders.sale_elsewhere(cs))

    @mock.patch("bravepos.crm.void_order")
    @mock.patch("bravepos.peak.void_receipt")
    def test_retagging_an_imported_order_applies_the_tag_rule(self, void_receipt, void_order):
        cs = cs_orders.edit_placed(self.billed(), {"tags": ["marketing"]}, self.agent)
        self.assertEqual((cs.source, cs.payment_method), ("marketing", "cash"))
        void_receipt.assert_called_once_with("RT-1001")     # a new source is a new bill

    @mock.patch("bravepos.crm.void_order")
    @mock.patch("bravepos.peak.void_receipt")
    def test_changing_the_products_moves_the_bill_to_bravepos(self, void_receipt, void_order):
        cs = cs_orders.edit_placed(self.billed(), {"items": [
            {"product_id": str(self.cake.id), "qty": 1}, {"product_id": str(self.cookie.id), "qty": 4}]}, self.agent)
        void_receipt.assert_called_once_with("RT-1001")
        self.assertEqual(void_order.call_args.args[0], 555)
        self.assertFalse(cs_orders.sale_elsewhere(cs))
        self.assertIsNotNone(cs.order)
        self.assertEqual(cs.order.status, "completed")
        # It was paid 1300 in Shopster; the new bill is 1200 + 380 + 120 − 210 = 1490.
        self.assertEqual((cs.paid_amount, cs.total, cs.outstanding),
                         (Decimal("1300.00"), Decimal("1490.00"), Decimal("190.00")))
        # From here it is an ordinary order: the next edit re-rings, nothing more is voided.
        cs = cs_orders.edit_placed(cs, {"delivery_fee": "150"}, self.agent)
        void_receipt.assert_called_once()
        self.assertEqual(len(cs.sale_history), 1)

    @mock.patch("bravepos.peak.void_receipt")
    def test_if_peak_will_not_void_nothing_changes(self, void_receipt):
        from bravepos.peak import PeakVoidFailed
        void_receipt.side_effect = PeakVoidFailed("resCode 500")
        cs = self.billed()
        with self.assertRaisesMessage(cs_orders.CsOrderError, "Could not void Shopster's PEAK receipt RT-1001"):
            cs_orders.edit_placed(cs, {"items": [{"product_id": str(self.cookie.id), "qty": 1}]}, self.agent)
        cs.refresh_from_db()
        self.assertTrue(cs_orders.sale_elsewhere(cs))
        self.assertEqual(len(cs.items), 2)
        self.assertFalse(Order.objects.exists())

    def test_an_order_whose_receipt_is_unknown_is_not_taken_over(self):
        cs = self.imported(peak_response={"queue": "q1"})
        with self.assertRaisesMessage(cs_orders.CsOrderError, "was never recorded"):
            cs_orders.edit_placed(cs, {"items": [{"product_id": str(self.cookie.id), "qty": 1}]}, self.agent)

    @mock.patch("bravepos.crm.void_order")
    @mock.patch("bravepos.peak.void_receipt")
    def test_cancelling_voids_shopsters_bill(self, void_receipt, void_order):
        cs = cs_orders.cancel(self.billed(), self.agent)
        self.assertEqual(cs.status, "cancelled")
        void_receipt.assert_called_once_with("RT-1001")
        void_order.assert_called_once()
        self.assertFalse(Order.objects.exists())

    @mock.patch("bravepos.crm.void_order", side_effect=Exception("CRM down"))
    @mock.patch("bravepos.peak.void_receipt")
    def test_a_crm_failure_does_not_block_and_is_noted(self, void_receipt, void_order):
        cs = cs_orders.cancel(self.billed(), self.agent)
        self.assertEqual(cs.status, "cancelled")
        self.assertIn("CRM down", CsOrder.objects.get(pk=cs.pk).shopster_billing["crm_void_failed"])

    def test_shopsters_own_page_links_are_dropped_and_source_names_kept(self):
        cs = self.imported(order_source_id=1604, order_source_name="NAMTAN (Silom Addict)",
                           order_source_url="https://shopster.ai/en/app/orders/take-order/?x=1")
        self.assertEqual((cs.source, cs.source_name, cs.chat_url), ("shop", "NAMTAN (Silom Addict)", ""))

    def test_shopsters_shipping_distance_and_duration_come_over(self):
        cs = self.imported(shipping_distance=6419, shipping_duration=64)
        self.assertEqual((cs.shipping_distance, cs.shipping_duration), (6419, 64))
        self.assertIn("Shipping distance: 6.419km", cs_orders.logistics_summary(cs)["text"])

    def test_an_unknown_product_still_shows_by_its_shopster_name(self):
        cs = self.imported(cart_chat=[{"items": [{"id": "77777", "itemType": "product", "price": 100, "quantity": 1}]}])
        self.assertEqual((cs.items[0]["product_id"], cs.items[0]["name"]), (None, "Shopster product 77777"))

    def test_the_cakes_customisation_and_reference_photos_come_over(self):
        cs = self.imported(cart_chat=[{"items": [
            {"id": "48000", "itemType": "product", "price": 1200, "quantity": 1,
             "notes": [{"variant": 1786, "value": "Happy birthday Nok"}],
             "files": [{"variant": 1823, "value": "https://cdn.example.test/ref/abc.jpg"}]}]}])
        self.assertNotIn("note", cs.items[0])
        self.assertTrue(cs.customer_note.endswith("Forest Fairy Cake: Happy birthday Nok"))
        self.assertEqual([(s.kind, s.url) for s in cs.slips.all()],
                         [("reference", "https://cdn.example.test/ref/abc.jpg")])
        lines = cs_orders.slip_lines(cs)
        self.assertIn("Comments:", "\n".join(lines))
        self.assertIn("  --- Reference File: Attached", lines)


class CommandTests(ShopsterTestCase):
    def run_cmd(self, *args):
        out = StringIO()
        with mock.patch("bravepos.shopster_import.read_drivers", return_value=[{"name": "Inter Express", "phone": ""}]), \
                mock.patch("bravepos.shopster_import.read_tiktok_skus", return_value=[]), \
                mock.patch("bravepos.shopster_import.read_sold_product_ids", return_value=[]), \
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
