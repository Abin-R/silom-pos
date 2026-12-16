"""Customer-service orders: draft → placed when paid → edited / cancelled / fulfilled.

Run:
    python manage.py test bravepos.tests.test_cs_orders --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import datetime
from decimal import Decimal

from django.test import TestCase
from django.utils import timezone

from bravepos import cs_orders
from bravepos.cs_orders import CsOrderError
from bravepos.models import AddOn, Branch, CsOrder, CsSlip, Customer, Order, Product, StockMovement
from bravepos.tests.test_user_management_and_audit import make_user


def soon():
    return timezone.now() + datetime.timedelta(days=2)


class CsOrderTestCase(TestCase):
    def setUp(self):
        self.bio = Branch.objects.create(name="BIO HOUSE")
        self.cs = Branch.objects.create(name="Biohouse CS team", is_cs=True)
        self.other = Branch.objects.create(name="Silom")
        self.cake = Product.objects.create(branch=self.cs, name="Forest Fairy Cake",
                                           price=Decimal("1200.00"), stock=10)
        self.cookie = Product.objects.create(branch=self.cs, name="Red Velvet Cookie",
                                             price=Decimal("95.00"), stock=50)
        self.sign = AddOn.objects.create(branch=self.cs, name="Congrats sign", price=Decimal("50.00"))
        self.agent = make_user(username="agent", email="agent@example.com", role="admin")

    def draft(self, **over):
        data = {
            "customer_name": "Khun Ploy", "phone": "081 234 5678", "source": "line",
            "chat_url": "https://chat.rollingpinn.com/app/conversations/1",
            "items": [{"product_id": str(self.cake.id), "qty": 1, "price": "1",
                       "add_ons": [{"add_on_id": str(self.sign.id)}]},
                      {"product_id": str(self.cookie.id), "qty": 2}],
            "is_delivery": True, "address": "1 Silom Rd", "lat": "13.72", "lng": "100.53",
            "delivery_at": soon(), "delivery_fee": "120", "payment_method": "transfer",
        }
        data.update(over)
        cs = cs_orders.save_draft(data, self.agent)
        if cs.payment_method == "transfer":
            CsSlip.objects.create(cs_order=cs, data=b"jpeg")
        return cs


class ThaiPhoneTests(CsOrderTestCase):
    """Owner, 2026-12-16: a Thai number of the wrong length is refused when
    the order is placed (the CRM refuses it, so no points)."""

    def test_a_wrong_length_thai_number_cannot_be_placed(self):
        cs = self.draft(phone="+66812345")                 # too short
        self.assertEqual(cs.phone, "+66812345")              # a draft still saves
        with self.assertRaises(CsOrderError) as caught:
            cs_orders.place(cs, self.agent)
        self.assertIn("not a complete Thai number", " ".join(caught.exception.errors))

    def test_a_doubled_66_is_tidied_and_places(self):
        cs = self.draft(phone="+6666812345678")
        self.assertEqual(cs.phone, "+66812345678")
        self.assertEqual(cs_orders.place(cs, self.agent).status, "placed")

    def test_landlines_and_other_countries_place(self):
        for phone in ("+6626625644", "+919342817381"):
            with self.subTest(phone=phone):
                self.assertEqual(cs_orders.place(self.draft(phone=phone), self.agent).status, "placed")


class DraftTests(CsOrderTestCase):
    def test_a_draft_is_numbered_priced_by_the_server_and_moves_nothing(self):
        cs = self.draft()
        self.assertEqual(cs.reference, "CS000001")
        self.assertEqual(cs.items[0]["price"], "1200.00")     # the page sent 1
        # 1200 + 50 sign + 2 × 95 + 120 delivery
        self.assertEqual(cs.goods_total, Decimal("1560.00"))
        self.assertEqual(cs.total, Decimal("1560.00"))
        self.assertEqual(cs.status, "draft")
        self.assertFalse(Order.objects.exists())
        self.assertFalse(StockMovement.objects.exists())
        self.assertEqual(cs.branch, self.cs)
        self.assertEqual(cs.pickup_branch, self.bio)

    def test_the_customer_is_found_or_added_by_phone(self):
        cs = self.draft()
        self.assertEqual(cs.phone, "+66812345678")
        self.assertEqual(cs.customer.phone, "+66812345678")
        again = self.draft()
        self.assertEqual(again.customer_id, cs.customer_id)
        self.assertEqual(Customer.objects.count(), 1)

    def test_references_count_up(self):
        self.draft()
        self.assertEqual(self.draft().reference, "CS000002")

    def test_a_product_the_cs_branch_does_not_sell_is_refused(self):
        stranger = Product.objects.create(branch=self.other, name="Silom only", price=Decimal("10"))
        with self.assertRaises(CsOrderError):
            self.draft(items=[{"product_id": str(stranger.id), "qty": 1}])

    def test_unknown_sources_and_tags_are_refused_or_dropped(self):
        with self.assertRaises(CsOrderError):
            self.draft(source="carrier pigeon")
        self.assertEqual(self.draft(tags=["marketing", "vip"]).tags, ["marketing"])

    def test_discounts_never_take_the_order_below_zero(self):
        cs = self.draft(extra_discount="99999")
        self.assertEqual(cs.total, Decimal("0.00"))

    def test_beam_card_adds_the_card_fee(self):
        cs = self.draft(payment_method="beam_card")
        self.assertGreater(cs.total, cs.goods_total)


class PlacingTests(CsOrderTestCase):
    def test_what_a_placed_order_needs_is_listed(self):
        cs = cs_orders.save_draft({"source": "line", "is_delivery": True,
                                   "payment_method": "transfer"}, self.agent)
        errors = " ".join(cs_orders.placing_errors(cs))
        for words in ("no products", "chat link", "phone number", "name is required",
                      "address", "map pin", "date and time", "payment slip"):
            self.assertIn(words, errors)

    def test_a_shop_order_needs_no_phone_or_time(self):
        cs = self.draft(source="shop", phone="", chat_url="", delivery_at=None,
                        is_delivery=False, delivery_fee="0", payment_method="cash")
        self.assertEqual(cs_orders.placing_errors(cs), [])

    def test_placing_a_transfer_rings_up_a_normal_sale(self):
        cs = cs_orders.place(self.draft(extra_charge="80", extra_charge_reason="Foam box + dry ice",
                                        extra_discount="40"), self.agent)
        order = cs.order
        self.assertEqual((cs.status, order.branch, order.source, order.payment_method),
                         ("placed", self.cs, "cs", "Transfer"))
        self.assertEqual(order.total, cs.total)
        self.assertEqual(cs.paid_amount, cs.total)
        self.assertEqual(order.discount_amount, Decimal("40.00"))
        names = list(order.items.filter(parent__isnull=True).values_list("name", flat=True))
        self.assertEqual(names, ["Forest Fairy Cake", "Red Velvet Cookie", "Delivery fee",
                                 "Foam box + dry ice"])
        self.assertTrue(order.items.filter(name="Congrats sign").exists())
        self.cake.refresh_from_db()
        self.assertEqual(self.cake.stock, 9)

    def test_a_beam_order_is_not_placed_by_hand(self):
        with self.assertRaises(CsOrderError):
            cs_orders.place(self.draft(payment_method="beam_qr"), self.agent)

    def test_beam_paying_in_full_places_it(self):
        cs = self.draft(payment_method="beam_qr")
        placed = cs_orders.record_beam_payment(cs, cs.total, charge_id="ch_1", link_id="lk_1",
                                               staff=self.agent)
        self.assertEqual(placed.status, "placed")
        self.assertEqual((placed.order.payment_method, placed.order.beam_charge_id),
                         ("Beam QR", "ch_1"))

    def test_a_part_payment_is_kept_but_does_not_place_it(self):
        cs = self.draft(payment_method="beam_qr")
        cs = cs_orders.record_beam_payment(cs, Decimal("10"))
        self.assertEqual((cs.status, cs.paid_amount), ("draft", Decimal("10")))
        self.assertEqual(cs.outstanding, cs.total - 10)
        cs = cs_orders.record_beam_payment(cs, cs.outstanding)
        self.assertEqual(cs.status, "placed")

    def test_a_placed_order_is_not_placed_twice(self):
        cs = cs_orders.place(self.draft(), self.agent)
        with self.assertRaises(CsOrderError):
            cs_orders.place(cs, self.agent)
        self.assertEqual(Order.objects.count(), 1)


class AfterPlacingTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.placed = cs_orders.place(self.draft(), self.agent)

    def test_an_edit_voids_the_sale_and_rings_up_the_corrected_one(self):
        first = self.placed.order
        self.placed.printed_at = timezone.now()
        self.placed.save(update_fields=["printed_at"])
        cs = cs_orders.edit_placed(self.placed, {"items": [
            {"product_id": str(self.cake.id), "qty": 2}]}, self.agent)
        first.refresh_from_db()
        self.assertEqual((first.status, first.stock_returned), ("cancel", True))
        self.assertEqual(cs.sale_history, [first.order_number])
        self.assertNotEqual(cs.order_id, first.pk)
        self.cake.refresh_from_db()
        self.cookie.refresh_from_db()
        self.assertEqual((self.cake.stock, self.cookie.stock), (8, 50))
        self.assertTrue(cs.needs_reprint)
        # 2 × 1200 + 120 = 2520, against 1560 paid
        self.assertEqual(cs.outstanding, Decimal("960.00"))

    def test_a_beam_top_up_settles_the_difference(self):
        cs = cs_orders.edit_placed(self.placed, {"items": [
            {"product_id": str(self.cake.id), "qty": 2}]}, self.agent)
        cs = cs_orders.record_beam_payment(cs, cs.outstanding)
        self.assertEqual(cs.outstanding, Decimal("0"))

    def test_cancelling_voids_the_sale_and_returns_stock(self):
        cs = cs_orders.cancel(self.placed, self.agent)
        self.assertEqual(cs.status, "cancelled")
        self.assertEqual(cs.order.status, "cancel")
        self.cake.refresh_from_db()
        self.assertEqual(self.cake.stock, 10)

    def test_fulfilling(self):
        cs = cs_orders.fulfil(self.placed, self.agent)
        self.assertEqual(cs.status, "fulfilled")
        with self.assertRaises(CsOrderError):
            cs_orders.edit_placed(cs, {}, self.agent)

    def test_a_draft_cannot_be_fulfilled(self):
        with self.assertRaises(CsOrderError):
            cs_orders.fulfil(self.draft(), self.agent)


class NoCsBranchTests(TestCase):
    def test_saying_so_when_no_branch_is_ticked(self):
        with self.assertRaises(CsOrderError) as raised:
            cs_orders.save_draft({}, None)
        self.assertIn("CS team branch", str(raised.exception))


class SlipTests(CsOrderTestCase):
    def test_a_slip_photo_is_kept_downscaled_with_the_order(self):
        import io
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (3000, 2000), "white").save(buf, "PNG")
        buf.seek(0)
        cs = self.draft(payment_method="cash")
        slip = cs_orders.add_slip(cs, buf, self.agent)
        self.assertEqual((slip.width, slip.height), (1600, 1067))
        self.assertTrue(bytes(slip.data).startswith(b"\xff\xd8"))   # JPEG

    def test_something_that_is_not_an_image_is_refused(self):
        import io
        from bravepos import images
        with self.assertRaises(images.InvalidImage):
            cs_orders.add_slip(self.draft(), io.BytesIO(b"not an image"), self.agent)


class RewardTests(CsOrderTestCase):
    """The one CRM reward on an order: priced by the server, not the page."""

    def test_a_fixed_reward(self):
        cs = self.draft(crm_reward={"id": 1, "title": "฿100 off", "kind": "fixed", "discount_value": 100},
                        reward_discount="999")
        self.assertEqual(cs.reward_discount, Decimal("100.00"))
        self.assertEqual(cs.total, Decimal("1460.00"))

    def test_a_percent_reward_is_capped(self):
        cs = self.draft(crm_reward={"id": 2, "kind": "percent", "discount_value": 10,
                                    "max_discount_amount": 50})
        self.assertEqual(cs.reward_discount, Decimal("50.00"))

    def test_the_extra_discount_and_a_reward_go_together(self):
        cs = self.draft(extra_discount="60",
                        crm_reward={"id": 1, "kind": "fixed", "discount_value": 100})
        self.assertEqual(cs.total, Decimal("1400.00"))

    def test_a_free_item_reward_takes_nothing_off_the_price(self):
        cs = self.draft(crm_reward={"id": 3, "kind": "free", "title": "Free cookie"})
        self.assertEqual(cs.reward_discount, Decimal("0"))

    def test_the_minimum_is_on_the_goods(self):
        cs = self.draft(crm_reward={"id": 1, "title": "Big spender", "kind": "fixed",
                                    "discount_value": 100, "min_order_amount": 5000})
        self.assertTrue(any("Big spender" in e for e in cs_orders.placing_errors(cs)))


class TagRuleTests(CsOrderTestCase):
    """Tags that set the source (and cash), as Shopster's take-order page did,
    so PEAK files the order the way accounting agreed."""

    def test_a_marketing_order_is_marketing_and_cash_whatever_was_sent(self):
        cs = self.draft(tags=["marketing"], source="line", payment_method="beam_qr")
        self.assertEqual((cs.source, cs.payment_method), ("marketing", "cash"))

    def test_free_wins_over_marketing_as_in_shopster(self):
        self.assertEqual(self.draft(tags=["marketing", "free"]).source, "compensation")

    def test_corporate_tags_and_staff_only(self):
        self.assertEqual(self.draft(tags=["no_receipt_corporate"]).source, "corporate")
        self.assertEqual(self.draft(tags=["advance_corporate"]).source, "corporate")
        self.assertEqual(self.draft(tags=["staff_only"]).source, "shop")

    def test_hr_is_hr_and_cash(self):
        cs = self.draft(tags=["hr"], payment_method="transfer")
        self.assertEqual((cs.source, cs.payment_method), ("hr", "cash"))

    def test_a_marketing_or_hr_source_is_cash_without_the_tag(self):
        for source in ("marketing", "hr"):
            cs = self.draft(tags=[], source=source, payment_method="beam_qr", chat_url="")
            self.assertEqual(cs.payment_method, "cash", source)
        self.assertEqual(self.draft(tags=[], source="line", payment_method="beam_qr").payment_method, "beam_qr")

    def test_no_deciding_tag_leaves_the_source_alone(self):
        self.assertEqual(self.draft(tags=[], source="instagram").source, "instagram")
