"""CS orders and the CRM (points on goods, source "online", one reward checked
before payment, reversed on void), the Customer service role, and the audit
trail of who changed a CS order.

Run:
    python manage.py test bravepos.tests.test_cs_loyalty_and_role --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import json
from decimal import Decimal
from unittest import mock

from django.test import Client
from django.urls import reverse

from bravepos import crm, cs_orders, loyalty
from bravepos.models import AuditLog, CsOrder, Order, Staff
from bravepos.tests.test_cs_orders import CsOrderTestCase
from bravepos.tests.test_user_management_and_audit import make_user, sign_in

REWARD = {"id": 41, "title": "฿100 off", "redeemable": True, "kind": "fixed",
          "discount_value": 100.0, "min_order_amount": None, "max_discount_amount": None}


def member(*rewards):
    return {"enabled": True, "member": {"id": 1}, "rewards": list(rewards)}


class CsLoyaltyTestCase(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.cs.crm_branch_id = 7
        self.cs.save()
        patches = [
            mock.patch("bravepos.loyalty.enabled_for", return_value=True),
            mock.patch("bravepos.crm.record_order", return_value={"order_id": 900}),
            mock.patch("bravepos.crm.void_order", return_value={}),
            mock.patch("bravepos.loyalty.member_for_customer", return_value=member(REWARD)),
        ]
        self.enabled, self.record, self.void, self.lookup = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    def place(self, **over):
        cs = self.draft(**over)
        with self.captureOnCommitCallbacks(execute=True):
            return cs_orders.place(cs, self.agent)


class FilingTests(CsLoyaltyTestCase):
    def test_a_placed_order_earns_points_on_goods_only_as_online(self):
        cs = self.place()
        kwargs = self.record.call_args.kwargs
        # 1560 total − 120 delivery.
        self.assertEqual(Decimal(kwargs["amount"]), Decimal("1440.00"))
        self.assertEqual(kwargs["source"], crm.ONLINE_SOURCE)
        self.assertEqual(kwargs["branch_id"], 7)
        self.assertEqual(kwargs["receipt_id"], cs.order.order_number)
        self.assertEqual(kwargs["reward_ids"], [])
        self.assertEqual(Order.objects.get(pk=cs.order_id).crm_order_id, 900)

    def test_a_tiktok_order_earns_no_points(self):
        self.place(source="tiktok_shop")
        self.record.assert_not_called()

    def test_the_reward_is_sent_with_the_products_as_its_minimum_base(self):
        cs = self.place(crm_reward=REWARD, extra_discount="50")
        kwargs = self.record.call_args.kwargs
        self.assertEqual(kwargs["reward_ids"], [41])
        # 1200 + 50 sign + 2 × 95: CS's extra discount does not count against the reward.
        self.assertEqual(Decimal(kwargs["amount_before_discount"]), Decimal("1440.00"))
        self.assertEqual(cs.reward_discount, Decimal("100.00"))

    def test_cancelling_reverses_the_crm_order(self):
        cs = self.place()
        with self.captureOnCommitCallbacks(execute=True):
            cs_orders.cancel(cs, self.agent)
        self.void.assert_called_once()
        self.assertEqual(self.void.call_args.args[0], 900)

    def test_an_edit_that_re_rings_files_the_new_sale_and_voids_the_old(self):
        cs = self.place(crm_reward=REWARD)
        old = cs.order.order_number
        self.record.return_value = {"order_id": 901}
        with self.captureOnCommitCallbacks(execute=True):
            cs = cs_orders.edit_placed(cs, {"delivery_fee": "150"}, self.agent)
        self.void.assert_called_once()
        self.assertNotEqual(self.record.call_args.kwargs["receipt_id"], old)
        self.assertEqual(self.record.call_args.kwargs["reward_ids"], [41])

    def test_a_till_sale_is_still_filed_as_retail(self):
        cs = self.place()
        order = Order.objects.get(pk=cs.order_id)
        Order.objects.filter(pk=order.pk).update(source="counter", crm_order_id=None)
        order.refresh_from_db()
        loyalty.record_sale(order)
        self.assertEqual(self.record.call_args.kwargs["source"], crm.POS_SOURCE)

    def test_a_crm_failure_never_stops_the_sale(self):
        self.record.side_effect = crm.CrmError("down")
        cs = self.place()
        self.assertEqual(cs.status, "placed")
        self.assertIsNone(Order.objects.get(pk=cs.order_id).crm_order_id)


class RewardCheckTests(CsLoyaltyTestCase):
    def test_a_reward_no_longer_waiting_stops_placing(self):
        self.lookup.return_value = member()
        cs = self.draft(crm_reward=REWARD)
        with self.assertRaisesMessage(cs_orders.CsOrderError, "no longer waiting to be used"):
            cs_orders.place(cs, self.agent)
        self.assertEqual(CsOrder.objects.get(pk=cs.pk).status, "draft")

    def test_the_reward_terms_come_from_the_crm_not_the_page(self):
        cs = self.draft(crm_reward={**REWARD, "discount_value": 1000.0})
        self.assertEqual(cs.reward_discount, Decimal("1000.00"))      # as the page sent it
        cs = cs_orders.place(cs, self.agent)
        self.assertEqual(cs.reward_discount, Decimal("100.00"))       # as the CRM has it
        self.assertEqual(cs.total, Decimal("1460.00"))

    def test_an_unreachable_crm_asks_cs_to_retry(self):
        self.lookup.side_effect = crm.CrmError("timeout")
        with self.assertRaisesMessage(cs_orders.CsOrderError, "Try again"):
            cs_orders.place(self.draft(crm_reward=REWARD), self.agent)

    @mock.patch("bravepos.gateways.beam_create_link")
    def test_a_beam_link_checks_the_reward_first(self, create):
        self.lookup.return_value = member()
        cs = self.draft(payment_method="beam_qr", crm_reward=REWARD)
        with self.assertRaises(cs_orders.CsOrderError):
            cs_orders.create_beam_link(cs, self.agent)
        create.assert_not_called()

    @mock.patch("bravepos.gateways.beam_create_link")
    def test_a_beam_link_needs_an_order_that_can_be_placed(self, create):
        cs = self.draft(payment_method="beam_qr", customer_name="")
        with self.assertRaisesMessage(cs_orders.CsOrderError, "name is required"):
            cs_orders.create_beam_link(cs, self.agent)
        create.assert_not_called()


class CsRoleTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.ploy = make_user(username="ploy", email="ploy@example.com", role="cs")
        self.client = Client()
        sign_in(self.client, self.ploy)

    def test_an_agent_reaches_the_customer_orders_pages(self):
        for name in ("cs_orders", "cs_take_order", "cs_drivers", "cs_options"):
            self.assertEqual(self.client.get(reverse(f"backoffice:{name}")).status_code, 200, name)
        page = self.client.get(reverse("backoffice:cs_orders"))
        self.assertContains(page, "Customer service")
        self.assertNotContains(page, reverse("backoffice:report_daily"))

    def test_an_agent_can_take_an_order(self):
        response = self.client.post(reverse("backoffice:cs_order_create"), json.dumps({
            "customer_name": "Khun Ploy", "phone": "0812345678", "source": "line",
            "items": [{"product_id": str(self.cookie.id), "qty": 1}]}), content_type="application/json")
        self.assertEqual(response.status_code, 201)
        self.assertEqual(CsOrder.objects.get().created_by, self.ploy)

    def test_an_agent_lands_on_orders_and_sees_nothing_else(self):
        self.assertRedirects(self.client.get(reverse("backoffice:dashboard")),
                             reverse("backoffice:cs_orders"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(reverse("backoffice:product_list")).status_code, 403)

    def test_an_agent_is_kept_off_the_till(self):
        self.assertIn("cs", Staff.BACKOFFICE_ONLY_ROLES)


class AgentAccountTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)       # an admin

    def test_an_admin_makes_an_agent_account_with_a_chatwoot_email(self):
        self.client.post(reverse("backoffice:user_new"), {
            "name": "Ploy", "username": "ploy", "role": "cs", "active": "on",
            "chatwoot_email": "ploy@therollingpinn.com"})
        agent = Staff.objects.get(username="ploy")
        self.assertEqual((agent.role, agent.chatwoot_email), ("cs", "ploy@therollingpinn.com"))

    def test_a_bad_chatwoot_email_is_refused(self):
        response = self.client.post(reverse("backoffice:user_new"), {
            "name": "Ploy", "username": "ploy", "role": "cs", "chatwoot_email": "ploy at chatwoot"})
        self.assertContains(response, "is not an email address")
        self.assertFalse(Staff.objects.filter(username="ploy").exists())


class AuditTests(CsOrderTestCase):
    def test_who_changed_a_cs_order_is_recorded(self):
        cs = self.draft()
        other = make_user(username="nok", email="nok@example.com", role="cs")
        client = Client()
        sign_in(client, other)
        client.post(reverse("backoffice:cs_order_detail", args=[cs.id]),
                    json.dumps({"internal_note": "gate B"}), content_type="application/json")
        entry = AuditLog.objects.filter(model="CsOrder", object_id=str(cs.id), action="update").latest("at")
        self.assertEqual(entry.actor, other)
        self.assertIn("internal_note", entry.changes)
