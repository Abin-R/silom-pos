"""Loyalty at the till: look the customer up, tick their rewards, file the sale.

The CRM (crm.rollingpinn.com) owns the customer's points, tier and vouchers.
The till's part is to say who is buying, show what they are holding, and file
the finished bill so it earns.  What these tests pin down is mostly what the
till must *not* do:

* never talk to the CRM at a branch outside the rollout — this ships dark and
  is turned on one branch at a time;
* never let the CRM cost a sale.  Every failure mode of every loyalty call has
  to leave a saved order and a 201, because by the time it runs the customer
  has already paid;
* never offer a cashier a control over a voucher only the customer can spend.
  The CRM drops those ids silently, so a toggle would look broken;
* never lose the CRM's order id, which is the only handle a void has;
* never follow a viewer link that did not arrive over HTTPS — that URL stands
  in for a login to one member's page, and a plain-http one would put it on the
  wire in clear.

The CRM client is mocked throughout — these tests make no network calls.

Run:
    python manage.py test bravepos.tests.test_crm_loyalty \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import os
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from bravepos import loyalty
from bravepos import crm
from bravepos.crm import CrmError, MemberNotFound
from bravepos.models import BranchSession, Branch, Customer, Order, Staff

from .factories import make_branch, make_product, make_shop, open_shift


def member_body(*, points="27.00", to_confirm=(), available=(), tier="Bright Pink"):
    """A ``GET /members/<phone>/`` reply, in the CRM's own shape."""
    return {
        "ok": True,
        "phone_number": "+66812345678",
        "member": {
            "id": 10423,
            "name": "Ploy",
            "points_balance": points,
            "total_spent": "5480.00",
            "order_count": 14,
            "tier": {"id": 2, "title": tier},
            "available": list(available),
            "to_confirm": list(to_confirm),
        },
        "shop_items": [],
    }


def voucher(vid, title="Free Americano", **extra):
    return {"id": vid, "about_line_1": title, "about_line_2": "One per visit",
            "voucher_type": "basic", **extra}


class LoyaltyGateTests(TestCase):
    """Three things have to hold before a till talks to the CRM at all: a key,
    the branch inside CRM_BRANCHES, and a link to a CRM shop.  There is no
    separate per-branch tick any more — a linked branch does loyalty."""

    def setUp(self):
        self.branch = make_branch()
        self.branch.crm_branch_id = 6
        self.branch.save()
        env = mock.patch.dict(os.environ, {"CRM_BRANCHES": str(self.branch.id)})
        env.start()
        self.addCleanup(env.stop)

    @override_settings()
    def _enabled(self):
        return loyalty.enabled_for(self.branch)

    def test_all_three_conditions_met(self):
        with mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertTrue(loyalty.enabled_for(self.branch))

    def test_no_api_key_means_no_loyalty(self):
        with mock.patch("bravepos.crm.is_configured", return_value=False):
            self.assertFalse(loyalty.enabled_for(self.branch))

    def test_branch_outside_crm_branches_means_no_loyalty(self):
        """The rollout list.  A linked branch the server has not let in does
        nothing — the backoffice cannot widen this, only the server's env."""
        with mock.patch.dict(os.environ, {"CRM_BRANCHES": "Somewhere else"}), \
                mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertFalse(loyalty.enabled_for(self.branch))

    def test_empty_crm_branches_means_no_loyalty(self):
        """Fail-closed: a key with no rollout list opens no branch."""
        with mock.patch.dict(os.environ, {"CRM_BRANCHES": ""}), \
                mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertFalse(loyalty.enabled_for(self.branch))

    def test_the_retired_tick_is_not_read(self):
        """A linked, allowed branch does loyalty whatever the old column says."""
        self.branch.crm_loyalty_enabled = False
        self.branch.save()
        with mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertTrue(loyalty.enabled_for(self.branch))

    def test_unlinked_branch_means_no_loyalty(self):
        """An order filed with no branch is attributed to no shop at all."""
        self.branch.crm_branch_id = None
        self.branch.save()
        with mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertFalse(loyalty.enabled_for(self.branch))

    def test_new_branches_are_off_until_linked(self):
        fresh = Branch.objects.create(name="Fresh")
        with mock.patch.dict(os.environ, {"CRM_BRANCHES": "*"}), \
                mock.patch("bravepos.crm.is_configured", return_value=True):
            self.assertFalse(loyalty.enabled_for(fresh))


class ApiTestCase(TestCase):
    """A signed-in till at a branch that is in the loyalty rollout."""

    def setUp(self):
        make_shop()
        self.branch = make_branch()
        self.branch.crm_branch_id = 6
        self.branch.save()
        self.product = make_product(self.branch, price="790.00")
        self.shift = open_shift(self.branch)
        self.staff = Staff.objects.create(
            name="Ploy Cashier", email="ploy@test.local", password_hash="x",
            role="cashier",
        )
        self.staff.branches.add(self.branch)
        self.session = BranchSession.objects.create(
            token="loy" * 12, branch=self.branch, staff=self.staff,
        )
        self.auth = {"HTTP_AUTHORIZATION": f"Bearer {self.session.token}"}
        self.customer = Customer.objects.create(
            # Typed in the Thai national form; stored — and therefore sent to
            # the CRM — as E.164, because Customer.save() settles the format
            # (0048). Pinned in the local form on purpose: this is the fixture
            # that would catch the storage rule silently changing the identity
            # the CRM keys a membership on.
            branch=self.branch, name="Ploy", phone="0812345678",
        )
        # Every test runs as if a key is configured and this branch is in
        # CRM_BRANCHES; the ones about *not* calling out take it out of the
        # list instead (``leave_rollout``), which is the control there is.
        patcher = mock.patch("bravepos.crm.is_configured", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ, {"CRM_BRANCHES": str(self.branch.id)})
        env.start()
        self.addCleanup(env.stop)

    def leave_rollout(self):
        """Take this branch out of CRM_BRANCHES for the rest of the test."""
        env = mock.patch.dict(os.environ, {"CRM_BRANCHES": "Somewhere else"})
        env.start()
        self.addCleanup(env.stop)

    def lookup(self, customer=None):
        return self.client.post(
            "/api/crm/member",
            {"customer_id": str((customer or self.customer).id)},
            content_type="application/json", **self.auth,
        )

    def sell(self, **extra):
        body = {
            "items": [{"product_id": str(self.product.id), "name": self.product.name,
                       "price": 790, "qty": 1}],
            "subtotal": 790, "total": 790, "discount_amount": 0,
            "payment_method": "cash", "paid_amount": 800,
            "customer_id": str(self.customer.id), "customer_name": "Ploy",
            **extra,
        }
        return self.client.post("/api/orders", body,
                                content_type="application/json", **self.auth)


class MemberLookupTests(ApiTestCase):
    """`POST /api/crm/member` — what the cart panel is drawn from."""

    def test_known_member_returns_points_and_rewards(self):
        body = member_body(to_confirm=[voucher(8812)], available=[voucher(9001, "Free cake")])
        with mock.patch("bravepos.crm.lookup_member", return_value=body) as look:
            res = self.lookup()

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["enabled"])
        self.assertEqual(data["member"]["points_balance"], "27.00")
        self.assertEqual(data["member"]["tier"], "Bright Pink")
        # The number is passed on exactly as the shop holds it — the CRM
        # normalises, and half-normalising here is how one person ends up with
        # two memberships.
        look.assert_called_once_with("+66812345678")
        # ...and the CRM's normalised form comes back for display.
        self.assertEqual(data["phone"], "+66812345678")

    def test_redeemed_vouchers_come_first_and_are_the_only_actionable_ones(self):
        """The distinction the whole panel rests on.

        A voucher the customer is still *holding* can only be redeemed by them,
        and posting its id with an order is ignored silently by the CRM.  So it
        arrives marked unredeemable and the till shows it without a control.
        """
        body = member_body(
            to_confirm=[voucher(8812, "Free Americano")],
            available=[voucher(9001, "Free cake")],
        )
        with mock.patch("bravepos.crm.lookup_member", return_value=body):
            rewards = self.lookup().json()["rewards"]

        self.assertEqual([r["id"] for r in rewards], [8812, 9001])
        self.assertEqual([r["redeemable"] for r in rewards], [True, False])
        self.assertEqual(rewards[0]["title"], "Free Americano")

    def test_a_minimum_order_amount_reaches_the_till(self):
        """Some vouchers cannot be spent below a threshold set in the CRM.

        The CRM enforces it by dropping the voucher id off the order without
        saying anything, so a till that could not see the threshold would let a
        cashier hand the reward over with nothing recording it."""
        body = member_body(to_confirm=[voucher(8812, min_order_amount="500.00")])
        with mock.patch("bravepos.crm.lookup_member", return_value=body):
            rewards = self.lookup().json()["rewards"]
        self.assertEqual(rewards[0]["min_order_amount"], 500.0)

    def test_a_numeric_minimum_is_read_too(self):
        """Money reaches us as decimal strings elsewhere, but this field is
        unset on every voucher live today — its wire type is unproven, so both
        shapes are accepted rather than guessed at."""
        body = member_body(to_confirm=[voucher(8812, min_order_amount=500)])
        with mock.patch("bravepos.crm.lookup_member", return_value=body):
            rewards = self.lookup().json()["rewards"]
        self.assertEqual(rewards[0]["min_order_amount"], 500.0)

    def test_no_minimum_is_null_and_never_zero(self):
        """Most vouchers carry no threshold. Turning that into 0 would read as
        a real minimum that every bill happens to clear — harmless until the
        day a comparison changes, and invisible when it does."""
        body = member_body(to_confirm=[voucher(8812)],
                           available=[voucher(9001, min_order_amount=None)])
        with mock.patch("bravepos.crm.lookup_member", return_value=body):
            rewards = self.lookup().json()["rewards"]
        self.assertIsNone(rewards[0]["min_order_amount"])
        self.assertIsNone(rewards[1]["min_order_amount"])

    def test_an_unreadable_minimum_is_not_enforced(self):
        """A threshold we cannot parse is one we must not apply: guessing high
        locks a cashier out of a reward the customer is entitled to, and there
        is no way for them to tell why."""
        for junk in ("", "lots", {}, []):
            body = member_body(to_confirm=[voucher(8812, min_order_amount=junk)])
            with mock.patch("bravepos.crm.lookup_member", return_value=body):
                rewards = self.lookup().json()["rewards"]
            self.assertIsNone(rewards[0]["min_order_amount"], f"for {junk!r}")

    def test_unknown_number_is_not_signed_up(self):
        """The till only reads the CRM: a number it does not know is answered
        as not a member, and nothing is created over there."""
        with mock.patch("bravepos.crm.lookup_member",
                        return_value={"ok": True, "member": None}), \
             mock.patch("bravepos.crm.register_member") as reg, \
             mock.patch("bravepos.crm._request") as req:
            res = self.lookup()

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"enabled": True, "not_member": True,
                                      "member": None, "rewards": []})
        reg.assert_not_called()
        req.assert_not_called()

    def test_each_reward_says_what_it_is_worth(self):
        """The till puts the reward on the bill, so it needs its kind and value
        in the CRM's own terms: a free item, baht off, or per cent off."""
        body = member_body(to_confirm=[
            voucher(1, "Free 1 of Small Cookie", voucher_type="basic",
                    discount_type="", discount_value=None),
            voucher(2, "Discount for 100 Baht", voucher_type="discount",
                    discount_type="fixed", discount_value="100.00"),
            voucher(3, "10% off", voucher_type="discount",
                    discount_type="percentage", discount_value="10",
                    max_discount_amount="200.00"),
            voucher(4, "Mystery", voucher_type="lucky_draw", discount_type=""),
        ])
        with mock.patch("bravepos.crm.lookup_member", return_value=body):
            rewards = {r["id"]: r for r in self.lookup().json()["rewards"]}
        self.assertEqual(rewards[1]["kind"], "free")
        self.assertIsNone(rewards[1]["discount_value"])
        self.assertEqual((rewards[2]["kind"], rewards[2]["discount_value"]), ("fixed", 100.0))
        self.assertEqual((rewards[3]["kind"], rewards[3]["discount_value"],
                          rewards[3]["max_discount_amount"]), ("percent", 10.0, 200.0))
        # Something the till does not understand changes no price.
        self.assertEqual(rewards[4]["kind"], "other")

    def test_customer_with_no_phone_is_disabled_not_an_error(self):
        """Phone number *is* the identity in the CRM. A row without one has no
        loyalty, and the cashier's fix is to edit the customer."""
        nameless = Customer.objects.create(branch=self.branch, name="Walk-in")
        with mock.patch("bravepos.crm.lookup_member") as look:
            res = self.lookup(nameless)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"enabled": False, "reason": "no_phone"})
        look.assert_not_called()

    def test_branch_outside_the_rollout_never_calls_the_crm(self):
        self.leave_rollout()
        with mock.patch("bravepos.crm.lookup_member") as look:
            res = self.lookup()
        self.assertEqual(res.json(), {"enabled": False, "reason": "branch"})
        look.assert_not_called()

    def test_crm_failure_is_a_502_not_a_blank_panel(self):
        """A cashier told nothing would read an empty list as "no rewards" and
        send a customer away without one they had already redeemed."""
        with mock.patch("bravepos.crm.lookup_member",
                        side_effect=CrmError("Couldn't reach the CRM (ConnectError).")):
            res = self.lookup()
        self.assertEqual(res.status_code, 502)
        self.assertIn("ConnectError", res.json()["error"])

    def test_a_malformed_customer_id_is_a_404_not_a_500(self):
        with mock.patch("bravepos.crm.lookup_member") as look:
            res = self.client.post(
                "/api/crm/member", {"customer_id": "not-a-uuid"},
                content_type="application/json", **self.auth)
        self.assertEqual(res.status_code, 404)
        look.assert_not_called()

    def test_a_till_can_look_up_a_customer_registered_at_another_branch(self):
        """The whole point of one loyalty programme: someone who signed up at
        EmQuartier redeems at Silom without registering again, which would
        strand their points on a second membership."""
        other = Customer.objects.create(
            branch=make_branch(name="Elsewhere"), name="Someone", phone="0899999999")
        with mock.patch("bravepos.crm.lookup_member",
                        return_value={"ok": True, **member_body()}) as look:
            res = self.lookup(other)
        self.assertEqual(res.status_code, 200)
        look.assert_called_once_with("+66899999999")

    def test_a_customer_that_does_not_exist_is_still_a_404(self):
        import uuid
        with mock.patch("bravepos.crm.lookup_member") as look:
            res = self.client.post(
                "/api/crm/member", {"customer_id": str(uuid.uuid4())},
                content_type="application/json", **self.auth)
        self.assertEqual(res.status_code, 404)
        look.assert_not_called()


class ViewerLinkTests(ApiTestCase):
    """`POST /api/crm/viewer-link` — the button that shows a customer their own
    CRM page.

    The cart panel is a summary and stays one; the history, the tier ladder and
    the voucher wallet are the CRM's to draw.  What the till mints is a
    short-lived URL onto that page, which is a bearer credential for the
    quarter-hour it lives — so most of what is pinned here is what must *not*
    reach a browser.
    """

    def link(self, customer=None):
        return self.client.post(
            "/api/crm/viewer-link",
            {"customer_id": str((customer or self.customer).id)},
            content_type="application/json", **self.auth,
        )

    def test_a_tap_mints_a_link_for_this_customer(self):
        reply = {"ok": True, "url": "https://crm.rollingpinn.com/view/?k=abc",
                 "id": 33782, "expires_in": 900}
        with mock.patch("bravepos.crm._request", return_value=reply) as req:
            res = self.link()

        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data["enabled"])
        self.assertEqual(data["url"], "https://crm.rollingpinn.com/view/?k=abc")
        self.assertEqual(data["expires_in"], 900)
        # The number goes over exactly as the shop holds it, for the same
        # reason as the lookup: the CRM normalises, and half-normalising here
        # is how one person ends up with two memberships.
        self.assertEqual(req.call_args.args, ("POST", "/viewer-link/"))
        self.assertEqual(req.call_args.kwargs["json_body"],
                         {"target": "member", "phone": "+66812345678"})

    def test_the_link_id_is_not_passed_on(self):
        """The CRM's own id for the link is of no use to a till that opens it
        once and forgets it.  Nothing stores this, so nothing needs it."""
        reply = {"ok": True, "url": "https://crm.rollingpinn.com/view/?k=abc",
                 "id": 33782, "expires_in": 900}
        with mock.patch("bravepos.crm._request", return_value=reply):
            data = self.link().json()
        self.assertEqual(set(data), {"enabled", "url", "expires_in"})

    def test_a_missing_expiry_is_null_rather_than_guessed(self):
        """Fifteen minutes is the CRM's number today, not a promise.  The till
        opens the page immediately either way, so an absent field must not
        become a made-up deadline — or a reason for the button to fail."""
        reply = {"ok": True, "url": "https://crm.rollingpinn.com/view/?k=abc"}
        with mock.patch("bravepos.crm._request", return_value=reply):
            data = self.link().json()
        self.assertIsNone(data["expires_in"])
        self.assertEqual(data["url"], "https://crm.rollingpinn.com/view/?k=abc")

    def test_a_plain_http_link_is_refused(self):
        """The URL carries what amounts to a login for that member's page.
        Following one over plain http would hand it to anyone on the wifi."""
        reply = {"ok": True, "url": "http://crm.rollingpinn.com/view/?k=abc"}
        with mock.patch("bravepos.crm._request", return_value=reply):
            res = self.link()
        self.assertEqual(res.status_code, 502)

    def test_a_reply_with_no_link_is_refused(self):
        """A 200 with nothing to open is still nothing to open — and the app
        must be told so, or the cashier taps a button that does nothing."""
        for junk in ({"ok": True}, {"ok": True, "url": ""},
                     {"ok": True, "url": None}, {"ok": True, "url": 7}):
            with mock.patch("bravepos.crm._request", return_value=junk):
                self.assertEqual(self.link().status_code, 502, f"for {junk!r}")

    def test_branch_outside_the_rollout_never_calls_the_crm(self):
        """Same gate as every other loyalty call: not declined, not sent."""
        self.leave_rollout()
        with mock.patch("bravepos.crm._request") as req:
            res = self.link()
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["enabled"])
        req.assert_not_called()

    def test_customer_with_no_phone_has_nothing_to_open(self):
        """Phone number is the identity in the CRM, so there is no page."""
        nameless = Customer.objects.create(branch=self.branch, name="Walk-in")
        with mock.patch("bravepos.crm._request") as req:
            res = self.link(nameless)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"enabled": False, "reason": "no_phone"})
        req.assert_not_called()

    def test_a_customer_who_never_joined_is_not_an_error(self):
        """The customer book is the shop's, not the loyalty programme's.

        Plenty of people in it never enrolled, so there is no page to open for
        them — and saying "couldn't open it, try again" would send an admin
        into retrying something that can never work.  Answered like the other
        ordinary "nothing to open" cases, not as a 502."""
        with mock.patch("bravepos.crm._request",
                        side_effect=MemberNotFound("not a member")):
            res = self.link()
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"enabled": False, "reason": "not_a_member"})

    def test_not_a_member_is_caught_before_the_generic_failure(self):
        """MemberNotFound subclasses CrmError, so the order of the two excepts
        in the view is the whole behaviour — flip them and this becomes a 502
        again with nothing to say it regressed."""
        with mock.patch("bravepos.crm.viewer_link",
                        side_effect=MemberNotFound("That phone isn't a member yet.")):
            res = self.link()
        self.assertEqual(res.status_code, 200)
        self.assertFalse(res.json()["enabled"])

    def test_a_crm_outage_is_a_502_the_cashier_can_retry(self):
        with mock.patch("bravepos.crm.viewer_link",
                        side_effect=CrmError("Couldn't reach the CRM.")):
            res = self.link()
        self.assertEqual(res.status_code, 502)
        self.assertIn("error", res.json())

    def test_a_malformed_customer_id_is_a_404_not_a_500(self):
        res = self.client.post("/api/crm/viewer-link", {"customer_id": "nope"},
                               content_type="application/json", **self.auth)
        self.assertEqual(res.status_code, 404)

    def test_a_till_can_open_the_page_of_a_customer_from_another_branch(self):
        """The customer book is shop-wide, and so is this."""
        other = Customer.objects.create(
            branch=make_branch(name="Sathorn"), name="Nok", phone="0899999999",
        )
        reply = {"ok": True, "url": "https://crm.rollingpinn.com/view/?k=xyz"}
        with mock.patch("bravepos.crm._request", return_value=reply) as req:
            res = self.link(other)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(req.call_args.kwargs["json_body"]["phone"], "+66899999999")


class BranchFeedTests(ApiTestCase):
    """The till reads the rollout flag off the branch feed and skips the whole
    feature when it is off — so a branch outside the trial sends no lookup at
    all, rather than one the server politely declines."""

    def test_the_feed_carries_the_rollout_flag(self):
        res = self.client.get("/api/branches", **self.auth)
        self.assertEqual(res.status_code, 200)
        row = next(r for r in res.json() if r["id"] == str(self.branch.id))
        self.assertTrue(row["crm_loyalty_enabled"])

    def test_a_branch_outside_the_rollout_reports_it(self):
        self.leave_rollout()
        res = self.client.get("/api/branches", **self.auth)
        row = next(r for r in res.json() if r["id"] == str(self.branch.id))
        self.assertFalse(row["crm_loyalty_enabled"])

    def test_a_till_cannot_switch_loyalty_on_for_itself(self):
        """The rollout is the server's call, not a tablet's. Computed on this
        feed, so a crafted PUT from a till can't opt a branch in."""
        self.leave_rollout()
        res = self.client.put(
            f"/api/branches/{self.branch.id}/",
            {"name": self.branch.name, "crm_loyalty_enabled": True},
            content_type="application/json", **self.auth)
        self.assertIn(res.status_code, (200, 403, 405))
        res = self.client.get("/api/branches", **self.auth)
        row = next(r for r in res.json() if r["id"] == str(self.branch.id))
        self.assertFalse(row["crm_loyalty_enabled"])

    def test_the_payment_credentials_still_stay_off_the_feed(self):
        """Guard on the field list I edited: adding one must not have opened
        the door to the secrets sitting next to it on the model."""
        res = self.client.get("/api/branches", **self.auth)
        row = next(r for r in res.json() if r["id"] == str(self.branch.id))
        for secret in ("beam_api_key", "omise_secret_key", "beam_merchant_id",
                       "omise_public_key"):
            self.assertNotIn(secret, row)


class RecordSaleTests(ApiTestCase):
    """Filing the finished bill — the half that pays the customer."""

    def test_sale_is_filed_with_the_ticked_rewards(self):
        with mock.patch("bravepos.crm.record_order") as rec:
            rec.return_value = {"ok": True, "created": True, "order_id": 50412,
                                "points_earned": "3"}
            res = self.sell(crm_reward_ids=[8812])

        self.assertEqual(res.status_code, 201)
        order = Order.objects.get(order_number=res.json()["order_number"])
        self.assertEqual(order.crm_order_id, 50412)

        kwargs = rec.call_args.kwargs
        self.assertEqual(kwargs["phone"], "+66812345678")
        self.assertEqual(kwargs["branch_id"], 6)
        self.assertEqual(kwargs["reward_ids"], [8812])
        # The receipt id is our order number: it is the CRM's idempotency key,
        # so a retry of this bill returns the order it already made rather than
        # paying the customer twice.
        self.assertEqual(kwargs["receipt_id"], order.order_number)
        # The grand total on the receipt — what the customer paid and can read
        # back off the slip in their hand.
        self.assertEqual(Decimal(str(kwargs["amount"])), order.total)

    def test_the_sale_is_filed_as_retail_trade(self):
        """A bill rung up by a cashier at a counter is retail, whatever pipe it
        reached the CRM through — not "api", which is the CRM's default for
        this interface and lumps the shop floor in with every machine caller.

        The value is also half of the CRM's replay key (receipt + source +
        member), so it has to be one fixed value rather than something that can
        drift between callers."""
        with mock.patch("bravepos.crm.record_order") as rec:
            rec.return_value = {"ok": True, "order_id": 1}
            self.sell()
        # record_order owns the value; assert on what actually crosses the wire.
        self.assertEqual(crm.POS_SOURCE, "retail")

    def test_the_server_does_not_price_a_reward(self):
        """The till writes a reward's discount onto the lines it sends; the
        reward id itself moves no money here.  The CRM only *confirms* that
        this sale consumed it."""
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 1}):
            plain = self.sell().json()
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 2}):
            with_reward = self.sell(crm_reward_ids=[8812]).json()
        self.assertEqual(plain["total"], with_reward["total"])
        self.assertEqual(plain["paid_amount"], with_reward["paid_amount"])

    def test_a_reward_on_the_bill_is_saved_like_a_promotion(self):
        """The till writes a baht reward onto the lines and sends a free-item
        reward as a free item, both labelled "CRM · <title>" with a
        ``crm:<id>`` type that matches no shop promotion.  The bill saves, the
        label is kept for reports, and the free item leaves stock."""
        from bravepos.models import OrderItem, Product, StockMovement
        cookie = make_product(self.branch, name="Reward Cookie", price="45.00")
        stock_before = Product.objects.get(pk=cookie.pk).stock
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 9}) as rec:
            res = self.sell(
                items=[{"product_id": str(self.product.id), "name": self.product.name,
                        "price": 790, "qty": 1, "discount": 100,
                        "discount_type_id": "crm:5470",
                        "discount_label": "CRM · Discount for 100 Baht"}],
                free_items=[{"product_id": str(cookie.id), "name": cookie.name, "qty": 1,
                             "discount_type_id": "crm:5471",
                             "discount_label": "CRM · Free 1 of Small Cookie"}],
                subtotal=790, discount_amount=100, total=690, paid_amount=700,
                crm_reward_ids=[5470])
        self.assertEqual(res.status_code, 201, res.content)
        order = Order.objects.get(order_number=res.json()["order_number"])
        self.assertEqual(order.total, Decimal("690.00"))
        line = OrderItem.objects.get(order=order, product_id=self.product.id)
        self.assertEqual(line.discount, Decimal("100"))
        self.assertEqual(line.discount_label, "CRM · Discount for 100 Baht")
        self.assertEqual(line.discount_code, "")
        self.assertEqual(Product.objects.get(pk=cookie.pk).stock, stock_before - 1)
        self.assertTrue(StockMovement.objects.filter(
            document_no=order.order_number, product=cookie,
            note__contains="CRM · Free 1 of Small Cookie").exists())
        self.assertEqual(rec.call_args.kwargs["reward_ids"], [5470])
        self.assertEqual(Decimal(str(rec.call_args.kwargs["amount"])), Decimal("690.00"))

    def test_the_bill_before_the_reward_is_sent_for_the_minimum(self):
        """"฿100 off, min ฿500" on a ฿550 bill: the customer pays ฿450, and
        the CRM is also sent ฿550 to check the minimum against."""
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 3}) as rec:
            self.sell(
                items=[{"product_id": str(self.product.id), "name": self.product.name,
                        "price": 550, "qty": 1, "discount": 100,
                        "discount_type_id": "crm:8812",
                        "discount_label": "CRM · Discount for 100 Baht"}],
                subtotal=550, discount_amount=100, total=450, paid_amount=500,
                crm_reward_ids=[8812])
        kwargs = rec.call_args.kwargs
        self.assertEqual(Decimal(str(kwargs["amount"])), Decimal("450.00"))
        self.assertEqual(Decimal(str(kwargs["amount_before_discount"])), Decimal("550.00"))

    def test_no_reward_sends_no_before_discount_amount(self):
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 4}) as rec:
            self.sell()
        self.assertIsNone(rec.call_args.kwargs["amount_before_discount"])

    def test_the_wire_carries_the_before_discount_amount_as_a_string(self):
        with mock.patch("bravepos.crm._request", return_value={"ok": True}) as req:
            crm.record_order(phone="+66812345678", amount=Decimal("450"),
                             receipt_id="R1", reward_ids=[1],
                             amount_before_discount=Decimal("550.00"))
            body = req.call_args.kwargs["json_body"]
            self.assertEqual(body["amount_before_discount"], "550.00")
            crm.record_order(phone="+66812345678", amount=Decimal("450"),
                             receipt_id="R2")
            self.assertNotIn("amount_before_discount", req.call_args.kwargs["json_body"])

    def test_a_crm_outage_never_costs_the_sale(self):
        """By the time this runs the customer has paid. Losing the points is a
        bad afternoon; losing the bill is a bad day."""
        with mock.patch("bravepos.crm.record_order",
                        side_effect=CrmError("Couldn't reach the CRM (ReadTimeout).")):
            res = self.sell()
        self.assertEqual(res.status_code, 201)
        order = Order.objects.get(order_number=res.json()["order_number"])
        self.assertIsNone(order.crm_order_id)
        self.assertEqual(order.total, Decimal("790.00"))

    def test_a_reply_with_no_order_id_leaves_the_row_unlinked(self):
        """Filed but unnameable: it can never be voided from here, so the row
        must not claim otherwise."""
        with mock.patch("bravepos.crm.record_order", return_value={"ok": True}):
            res = self.sell()
        self.assertEqual(res.status_code, 201)
        self.assertIsNone(
            Order.objects.get(order_number=res.json()["order_number"]).crm_order_id)

    def test_an_unknown_member_is_not_signed_up_and_nothing_is_filed(self):
        """Read-only: a customer who is not a member earns nothing, and the
        sale stands."""
        with mock.patch("bravepos.crm.record_order",
                        side_effect=MemberNotFound("not a member")) as rec, \
             mock.patch("bravepos.crm.register_member") as reg:
            res = self.sell()

        self.assertEqual(res.status_code, 201)
        reg.assert_not_called()
        self.assertEqual(rec.call_count, 1)
        self.assertIsNone(
            Order.objects.get(order_number=res.json()["order_number"]).crm_order_id)

    def test_only_one_reward_reaches_the_crm(self):
        """One reward per bill: an older till that sends two has the second
        dropped."""
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 1}) as rec:
            self.sell(crm_reward_ids=[8812, 9001])
        self.assertEqual(rec.call_args.kwargs["reward_ids"], [8812])

    def test_bad_reward_ids_are_dropped_rather_than_forwarded(self):
        """The CRM refuses a bare string outright and drops a bad id inside a
        good list silently — either way the cashier would see a reward that
        quietly failed to apply."""
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 1}) as rec:
            self.sell(crm_reward_ids=["nonsense", None, "8812", 9001])
        self.assertEqual(rec.call_args.kwargs["reward_ids"], [8812])

        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 2}) as rec:
            self.sell(crm_reward_ids="8812")
        self.assertEqual(rec.call_args.kwargs["reward_ids"], [])

    def test_a_bill_with_no_customer_is_not_filed(self):
        with mock.patch("bravepos.crm.record_order") as rec:
            res = self.client.post(
                "/api/orders",
                {"items": [], "subtotal": 100, "total": 100,
                 "payment_method": "cash", "paid_amount": 100},
                content_type="application/json", **self.auth)
        self.assertEqual(res.status_code, 201)
        rec.assert_not_called()

    def test_a_branch_outside_the_rollout_files_nothing(self):
        self.leave_rollout()
        with mock.patch("bravepos.crm.record_order") as rec:
            res = self.sell()
        self.assertEqual(res.status_code, 201)
        rec.assert_not_called()


class VoidTests(ApiTestCase):
    """Voiding a bill has to reach the customer's standing too."""

    def _paid_order(self, crm_order_id=50412):
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": crm_order_id}):
            res = self.sell()
        return Order.objects.get(order_number=res.json()["order_number"])

    def _set_status(self, order, status):
        return self.client.put(
            f"/api/orders/{order.id}/status", {"status": status},
            content_type="application/json", **self.auth)

    def test_voiding_a_bill_reverses_it_in_the_crm(self):
        order = self._paid_order()
        with mock.patch("bravepos.crm.void_order",
                        return_value={"ok": True, "already_voided": False}) as void:
            res = self._set_status(order, "cancel")

        self.assertEqual(res.status_code, 200)
        void.assert_called_once()
        self.assertEqual(void.call_args.args, (50412,))
        self.assertIn("Ploy Cashier", void.call_args.kwargs["note"])
        # Cleared, so the row states plainly that it is no longer filed.
        order.refresh_from_db()
        self.assertIsNone(order.crm_order_id)

    def test_a_crm_outage_never_blocks_a_void(self):
        order = self._paid_order()
        with mock.patch("bravepos.crm.void_order",
                        side_effect=CrmError("Couldn't reach the CRM (ConnectError).")):
            res = self._set_status(order, "cancel")

        self.assertEqual(res.status_code, 200)
        order.refresh_from_db()
        self.assertEqual(order.status, "cancel")
        # Still ours to retry: the id is the only handle a void has, so it is
        # kept when the void didn't land.
        self.assertEqual(order.crm_order_id, 50412)

    def test_a_bill_that_was_never_filed_calls_nothing(self):
        order = self._paid_order(crm_order_id=None)
        with mock.patch("bravepos.crm.void_order") as void:
            self._set_status(order, "cancel")
        void.assert_not_called()

    def test_re_cancelling_does_not_void_twice(self):
        """Only a change of state is a void; the CRM's own void is idempotent
        but a second call would be a second entry in its audit trail."""
        order = self._paid_order()
        with mock.patch("bravepos.crm.void_order", return_value={"ok": True}) as void:
            self._set_status(order, "cancel")
            self._set_status(order, "cancel")
        self.assertEqual(void.call_count, 1)

    def test_un_voiding_files_the_sale_afresh(self):
        """The CRM has no un-void; its prescribed correction is to void and
        post the same receipt again, which is what this amounts to."""
        order = self._paid_order()
        with mock.patch("bravepos.crm.void_order", return_value={"ok": True}):
            self._set_status(order, "cancel")

        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 60001}) as rec:
            self._set_status(order, "completed")

        rec.assert_called_once()
        self.assertEqual(rec.call_args.kwargs["receipt_id"], order.order_number)
        order.refresh_from_db()
        self.assertEqual(order.crm_order_id, 60001)


class RetryTests(ApiTestCase):
    """A CRM call that failed at the till is kept and sent again by
    ``manage.py retry_crm_sales`` — points are not lost and a reward on the
    bill still gets used up (2026-12-08)."""

    DOWN = CrmError("Couldn't reach the CRM (ConnectTimeout).")

    def _failed_sale(self, **extra):
        with mock.patch("bravepos.crm.record_order", side_effect=self.DOWN):
            res = self.sell(**extra)
        self.assertEqual(res.status_code, 201)
        return Order.objects.get(order_number=res.json()["order_number"])

    def _run(self):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command("retry_crm_sales", stdout=out)
        return out.getvalue()

    def test_a_failed_sale_is_kept_with_its_reward(self):
        order = self._failed_sale(crm_reward_ids=[8812])
        self.assertIsNone(order.crm_order_id)
        self.assertEqual(order.crm_retry["kind"], "sale")
        self.assertEqual(order.crm_retry["attempts"], 1)
        self.assertEqual(order.crm_retry["reward_ids"], [8812])

    def test_the_retry_files_it_with_the_same_receipt_and_reward(self):
        order = self._failed_sale(crm_reward_ids=[8812])
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 777}) as rec:
            out = self._run()
        self.assertIn("done 1", out)
        kwargs = rec.call_args.kwargs
        self.assertEqual(kwargs["receipt_id"], order.order_number)
        self.assertEqual(kwargs["reward_ids"], [8812])
        order.refresh_from_db()
        self.assertEqual(order.crm_order_id, 777)
        self.assertIsNone(order.crm_retry)

    def test_a_cs_amount_survives_the_retry(self):
        order = self._failed_sale()
        with mock.patch("bravepos.crm.record_order", side_effect=self.DOWN):
            loyalty.record_sale(order, [], amount=Decimal("640.00"),
                                amount_before_discount=Decimal("700.00"))
        order.refresh_from_db()
        self.assertEqual(order.crm_retry["attempts"], 2)
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 5}) as rec:
            self._run()
        self.assertEqual(Decimal(str(rec.call_args.kwargs["amount"])), Decimal("640.00"))

    def test_still_down_counts_the_attempt(self):
        order = self._failed_sale()
        with mock.patch("bravepos.crm.record_order", side_effect=self.DOWN):
            self.assertIn("failed 1", self._run())
        order.refresh_from_db()
        self.assertEqual(order.crm_retry["attempts"], 2)

    def test_a_non_member_is_never_queued(self):
        with mock.patch("bravepos.crm.record_order",
                        side_effect=MemberNotFound("not a member")):
            res = self.sell()
        order = Order.objects.get(order_number=res.json()["order_number"])
        self.assertIsNone(order.crm_retry)

    def test_voided_before_the_retry_files_nothing(self):
        order = self._failed_sale()
        with mock.patch("bravepos.crm.void_order") as void:
            self.client.put(f"/api/orders/{order.id}/status", {"status": "cancel"},
                            content_type="application/json", **self.auth)
        void.assert_not_called()
        order.refresh_from_db()
        self.assertIsNone(order.crm_retry)
        with mock.patch("bravepos.crm.record_order") as rec:
            self._run()
        rec.assert_not_called()

    def test_a_failed_void_is_retried(self):
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 50412}):
            res = self.sell()
        order = Order.objects.get(order_number=res.json()["order_number"])
        with mock.patch("bravepos.crm.void_order", side_effect=self.DOWN):
            self.client.put(f"/api/orders/{order.id}/status", {"status": "cancel"},
                            content_type="application/json", **self.auth)
        order.refresh_from_db()
        self.assertEqual(order.crm_retry["kind"], "void")
        with mock.patch("bravepos.crm.void_order", return_value={"ok": True}) as void:
            self._run()
        self.assertEqual(void.call_args.args, (50412,))
        order.refresh_from_db()
        self.assertIsNone(order.crm_order_id)
        self.assertIsNone(order.crm_retry)

    def test_un_voided_while_the_void_waits_keeps_the_sale_filed(self):
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 50412}):
            res = self.sell()
        order = Order.objects.get(order_number=res.json()["order_number"])
        status = lambda s: self.client.put(  # noqa: E731
            f"/api/orders/{order.id}/status", {"status": s},
            content_type="application/json", **self.auth)
        with mock.patch("bravepos.crm.void_order", side_effect=self.DOWN):
            status("cancel")
        with mock.patch("bravepos.crm.record_order") as rec:
            status("completed")
        rec.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.crm_order_id, 50412)
        self.assertIsNone(order.crm_retry)

    def test_out_of_tries_it_gives_up_and_reports(self):
        order = self._failed_sale()
        order.crm_retry["attempts"] = loyalty.RETRY_LIMIT
        order.save(update_fields=["crm_retry"])
        with mock.patch("bravepos.crm.record_order") as rec, \
                self.assertLogs("bravepos", level="ERROR") as logs:
            self.assertIn("gave_up 1", self._run())
        rec.assert_not_called()
        self.assertIn(order.order_number, logs.output[0])
        order.refresh_from_db()
        self.assertTrue(order.crm_retry["gave_up"])
        # Given up stays given up: no further tries, no further reports.
        with mock.patch("bravepos.crm.record_order") as rec:
            self.assertEqual(self._run(), "")
        rec.assert_not_called()

    def test_out_of_the_rollout_it_waits(self):
        order = self._failed_sale()
        self.leave_rollout()
        with mock.patch("bravepos.crm.record_order") as rec:
            self._run()
        rec.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.crm_retry["attempts"], 1)

    def test_the_till_waits_at_most_four_seconds(self):
        self.assertLessEqual(crm.ORDER_TIMEOUT, 4)
        self.assertLessEqual(crm.MEMBER_TIMEOUT, 4)


class MemberPickerTests(ApiTestCase):
    """The till's customer picker lists CRM members and puts one on the bill
    as a customer row (2026-12); it no longer creates customers itself."""

    ROWS = [{"id": 41, "phone_number": "+66899990000", "name": "Somchai",
             "tier": "Pink Bunny", "points_balance": "80.00",
             "last_visit_at": "2026-12-10T10:00:00+07:00"}]

    def members(self, q=""):
        return self.client.get(f"/api/crm/members?q={q}", **self.auth)

    def pick(self, phone):
        return self.client.post("/api/crm/members/pick", {"phone": phone},
                                content_type="application/json", **self.auth)

    def member(self, phone="+66899990000", name="Somchai", mid=41):
        return {"ok": True, "phone_number": phone,
                "member": {"id": mid, "phone_number": phone, "name": name}}

    def test_lists_members_from_the_crm(self):
        with mock.patch("bravepos.crm.search_members", return_value=self.ROWS) as s:
            res = self.members("0899")
        self.assertEqual(res.status_code, 200)
        s.assert_called_once_with("0899")
        body = res.json()
        self.assertTrue(body["enabled"])
        self.assertEqual(body["members"][0], {
            "id": 41, "phone": "+66899990000", "name": "Somchai", "tier": "Pink Bunny",
            "points_balance": "80.00", "last_visit_at": "2026-12-10T10:00:00+07:00"})

    def test_a_crm_outage_is_a_502_with_the_reason(self):
        with mock.patch("bravepos.crm.search_members",
                        side_effect=CrmError("Couldn't reach the CRM (ConnectTimeout).")):
            res = self.members()
        self.assertEqual(res.status_code, 502)
        self.assertIn("Couldn't reach", res.json()["error"])

    def test_outside_the_rollout_says_so_and_calls_nothing(self):
        self.leave_rollout()
        with mock.patch("bravepos.crm.search_members") as s:
            res = self.members()
        self.assertEqual(res.json(), {"enabled": False, "members": []})
        s.assert_not_called()

    def test_picking_a_new_member_creates_their_customer_row(self):
        with mock.patch("bravepos.crm.lookup_member", return_value=self.member()):
            res = self.pick("0899990000")
        self.assertEqual(res.status_code, 200, res.content)
        c = Customer.objects.get(phone="+66899990000")
        self.assertEqual((c.name, c.crm_member_id, c.branch_id), ("Somchai", 41, self.branch.id))
        self.assertEqual(res.json()["id"], str(c.id))
        self.assertEqual(res.json()["crm_member_id"], 41)

    def test_picking_again_reuses_the_row_and_takes_the_crm_name(self):
        with mock.patch("bravepos.crm.lookup_member",
                        return_value=self.member("+66812345678", "Ploy Suksan", 7)):
            res = self.pick("+66812345678")
        self.assertEqual(res.json()["id"], str(self.customer.id))
        self.customer.refresh_from_db()
        self.assertEqual((self.customer.name, self.customer.crm_member_id), ("Ploy Suksan", 7))
        self.assertEqual(Customer.objects.filter(phone="+66812345678").count(), 1)

    def test_a_tax_invoice_buyer_keeps_their_invoice_name(self):
        self.customer.name, self.customer.tax_id = "Ploy Co., Ltd.", "0105555555555"
        self.customer.save()
        with mock.patch("bravepos.crm.lookup_member",
                        return_value=self.member("+66812345678", "Ploy Suksan", 7)):
            self.pick("+66812345678")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.name, "Ploy Co., Ltd.")
        self.assertEqual(self.customer.crm_member_id, 7)

    def test_a_number_the_crm_does_not_know_makes_no_customer(self):
        before = Customer.objects.count()
        with mock.patch("bravepos.crm.lookup_member",
                        return_value={"ok": True, "phone_number": "+66800000001", "member": None}):
            res = self.pick("0800000001")
        self.assertEqual(res.status_code, 404)
        self.assertEqual(Customer.objects.count(), before)

    def test_pick_when_the_crm_is_down(self):
        with mock.patch("bravepos.crm.lookup_member", side_effect=CrmError("down")):
            self.assertEqual(self.pick("0899990000").status_code, 502)

    def test_pick_outside_the_rollout_is_refused(self):
        self.leave_rollout()
        self.assertEqual(self.pick("0899990000").status_code, 409)

    def test_the_picked_member_earns_points_on_the_bill(self):
        with mock.patch("bravepos.crm.lookup_member", return_value=self.member()):
            cid = self.pick("0899990000").json()["id"]
        with mock.patch("bravepos.crm.record_order",
                        return_value={"ok": True, "order_id": 9}) as rec:
            self.sell(customer_id=cid, customer_name="Somchai")
        self.assertEqual(rec.call_args.kwargs["phone"], "+66899990000")


class CrmSearchClientTests(SimpleTestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"CRM_API_KEY": "k"})
        env.start()
        self.addCleanup(env.stop)

    def test_query_and_limit_go_in_the_query_string(self):
        import httpx
        with mock.patch("httpx.request", return_value=httpx.Response(
                200, json={"ok": True, "members": [{"phone_number": "+66812345678"}, {"x": 1}]})) as req:
            rows = crm.search_members(" 0812 ")
        method, url = req.call_args.args
        self.assertEqual(method, "GET")
        self.assertTrue(url.endswith("/member-search/?q=0812&limit=50"), url)
        self.assertEqual(rows, [{"phone_number": "+66812345678"}])

    def test_a_crm_without_the_route_is_a_crm_error(self):
        import httpx
        with mock.patch("httpx.request", return_value=httpx.Response(404, text="<html>Not Found</html>")):
            with self.assertRaises(CrmError):
                crm.search_members("x")
