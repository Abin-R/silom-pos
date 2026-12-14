"""The server side of the take-order page: quotes, Beam links, the transfer QR,
the summary, customer lookup and the JSON API.

Run:
    python manage.py test bravepos.tests.test_cs_take_order_api --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import io
import json
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client, override_settings
from django.urls import reverse
from PIL import Image

from bravepos import cs_orders, lalamove, promptpay
from bravepos.models import CsOrder, CsSlip, Driver
from bravepos.tests.test_cs_orders import CsOrderTestCase, soon
from bravepos.tests.test_user_management_and_audit import sign_in


# ── Lalamove ────────────────────────────────────────────────────────────────
@override_settings(LALAMOVE_API_KEY="key", LALAMOVE_API_SECRET="secret",
                   LALAMOVE_BASE_URL="https://lalamove.test")
class LalamoveTests(CsOrderTestCase):
    def reply(self, status=200, body=None):
        return mock.Mock(status_code=status, json=mock.Mock(return_value=body))

    def test_the_request_is_signed_and_asks_for_the_vehicle(self):
        post = mock.Mock(return_value=self.reply(body={"data": {"priceBreakdown": {"total": "98"}}}))
        self.assertEqual(lalamove.quote("13.7", "100.5", "car", post=post), Decimal("98"))
        url = post.call_args.args[0]
        headers = post.call_args.kwargs["headers"]
        body = json.loads(post.call_args.kwargs["content"])
        self.assertEqual(url, "https://lalamove.test/v3/quotations")
        self.assertTrue(headers["Authorization"].startswith("hmac key:"))
        self.assertEqual(headers["Market"], "TH")
        self.assertEqual(body["data"]["serviceType"], "CAR")
        self.assertEqual(body["data"]["stops"][1]["coordinates"], {"lat": "13.7", "lng": "100.5"})

    def test_the_signature_is_lalamoves(self):
        import hashlib
        import hmac
        headers = lalamove.signed_headers("k", "s", "POST", "/v3/quotations", "{}", now_ms=1700000000000)
        raw = "1700000000000\r\nPOST\r\n/v3/quotations\r\n\r\n{}"
        expected = hmac.new(b"s", raw.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(headers["Authorization"], f"hmac k:1700000000000:{expected}")

    def test_no_price_is_an_error_cs_can_act_on(self):
        post = mock.Mock(return_value=self.reply(422, {"errors": [{"message": "Out of service area"}]}))
        with self.assertRaises(lalamove.LalamoveError) as raised:
            lalamove.quote("1", "1", "bike", post=post)
        self.assertIn("Out of service area", str(raised.exception))
        self.assertIn("Type the fee by hand", str(raised.exception))

    @override_settings(LALAMOVE_API_KEY="")
    def test_without_keys_it_says_so(self):
        with self.assertRaises(lalamove.LalamoveError):
            lalamove.quote("1", "1", "bike", post=mock.Mock())

    def test_the_fee_is_the_quote_plus_12_5_percent_rounded_up(self):
        self.assertEqual(lalamove.delivery_fee(Decimal("98")), Decimal("111"))     # 98 + ceil(12.25)
        self.assertEqual(lalamove.delivery_fee(Decimal("80")), Decimal("90"))      # 80 + 10


# ── PromptPay ───────────────────────────────────────────────────────────────
class PromptPayTests(CsOrderTestCase):
    def test_the_crc_is_ccitt_false(self):
        self.assertEqual(promptpay.crc16("123456789"), "29B1")

    def test_a_tax_id_payload_with_the_amount(self):
        text = promptpay.payload("0105563083534", Decimal("1560"))
        self.assertTrue(text.startswith("000201010212"))
        self.assertIn("0016A000000677010111" + "02130105563083534", text)
        self.assertIn("5802TH" + "5303764" + "54071560.00", text)
        self.assertEqual(text[-8:-4], "6304")
        self.assertEqual(promptpay.crc16(text[:-4]), text[-4:])

    def test_a_mobile_number_is_written_as_0066(self):
        self.assertIn("01130066812345678", promptpay.payload("081-234-5678"))


# ── Beam links ──────────────────────────────────────────────────────────────
def made(link_id, amount):
    return {"link_id": link_id, "payment_uri": f"https://pay.beam.test/{link_id}",
            "amount_total": Decimal(amount), "raw": {}}


def state(status, amount, charge="ch_1"):
    return {"status": status, "amount": Decimal(amount), "charge_id": charge}


@mock.patch("bravepos.gateways.beam_disable_link")
@mock.patch("bravepos.gateways.beam_get_link")
@mock.patch("bravepos.gateways.beam_create_link")
class BeamLinkTests(CsOrderTestCase):
    def test_a_draft_gets_one_link_for_its_total(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        link = cs_orders.create_beam_link(cs, self.agent)
        self.assertEqual((link["amount"], link["kind"], link["status"]), (str(cs.total), "full", "active"))
        self.assertEqual(create.call_args.args[2], "qr")

    def test_a_new_link_switches_the_old_one_off(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        get.return_value = state("pending", 0)
        create.return_value = made("lk_2", cs.total)
        cs_orders.create_beam_link(CsOrder.objects.get(pk=cs.pk), self.agent)
        disable.assert_called_once()
        cs.refresh_from_db()
        self.assertEqual([l["status"] for l in cs.beam_links], ["disabled", "active"])

    def test_paying_the_link_places_the_draft(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        get.return_value = state("successful", cs.total)
        cs = cs_orders.sync_beam_links(cs)
        self.assertEqual(cs.status, "placed")
        self.assertEqual(cs.order.beam_charge_id, "ch_1")
        # Checking again records nothing twice.
        cs = cs_orders.sync_beam_links(cs)
        self.assertEqual(cs.paid_amount, cs.total)

    def test_a_paid_link_posts_shopsters_payment_card_once(self, create, get, disable):
        from bravepos import seatalk
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        get.return_value = state("successful", cs.total)
        with mock.patch.object(seatalk, "send_group_message_async") as send, \
                self.captureOnCommitCallbacks(execute=True):
            cs = cs_orders.sync_beam_links(cs)
        send.assert_called_once()
        group, message = send.call_args.args
        self.assertEqual(group, seatalk.CS_PAYMENT_GROUP_ID)
        elements = message["interactive_message"]["elements"]
        self.assertEqual(elements[0]["title"]["text"], f"Payment made by Rolling Pinn order {cs.reference}")
        self.assertIn("Amount: THB 1,560.00", elements[1]["description"]["text"])
        self.assertEqual([e["button"]["text"] for e in elements if e["element_type"] == "button"],
                         ["Open payment link"])       # no merchant id in the test: no Lighthouse button
        with mock.patch.object(seatalk, "send_group_message_async") as send, \
                self.captureOnCommitCallbacks(execute=True):
            cs_orders.sync_beam_links(cs)               # checking again posts nothing
        send.assert_not_called()

    def test_a_test_branchs_payment_card_goes_to_bot_testing(self, create, get, disable):
        from bravepos import seatalk
        self.cs.is_test = True
        self.cs.save()
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        get.return_value = state("successful", cs.total)
        with mock.patch.object(seatalk, "send_group_message_async") as send, \
                self.captureOnCommitCallbacks(execute=True):
            cs_orders.sync_beam_links(cs)
        self.assertEqual(send.call_args.args[0], seatalk.BOT_TESTING_GROUP_ID)

    def test_a_placed_order_gets_a_top_up_for_what_an_edit_added(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        cs = cs_orders.record_beam_payment(cs, cs.total)
        cs = cs_orders.edit_placed(cs, {"items": [{"product_id": str(self.cake.id), "qty": 2}]},
                                   self.agent)
        create.return_value = made("lk_t", cs.outstanding)
        link = cs_orders.create_beam_link(cs, self.agent)
        self.assertEqual((link["kind"], Decimal(link["amount"])), ("topup", cs.outstanding))

    def test_cancelling_switches_off_its_open_links(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        cs = cs_orders.cancel(CsOrder.objects.get(pk=cs.pk), self.agent)
        disable.assert_called_once()
        self.assertEqual([l["status"] for l in cs.beam_links], ["disabled"])

    def test_a_link_beam_will_not_switch_off_is_noted(self, create, get, disable):
        from bravepos.gateways import GatewayError
        cs = self.draft(payment_method="beam_qr")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        disable.side_effect = GatewayError("Beam is down")
        cs = cs_orders.cancel(CsOrder.objects.get(pk=cs.pk), self.agent)
        self.assertEqual(cs.status, "cancelled")
        self.assertEqual(cs.beam_links[0]["status"], "active")
        self.assertIn("Beam is down", cs.beam_links[0]["disable_failed"])

    def test_nothing_owed_no_link(self, create, get, disable):
        cs = self.draft(payment_method="beam_qr")
        cs = cs_orders.record_beam_payment(cs, cs.total)
        with self.assertRaises(cs_orders.CsOrderError):
            cs_orders.create_beam_link(cs, self.agent)

    def test_a_branch_without_beam_keys_is_refused_not_crashed(self, create, get, disable):
        from bravepos.gateways import GatewayConfigError
        cs = self.draft(payment_method="beam_qr")
        create.side_effect = GatewayConfigError("Beam credentials not configured.")
        with self.assertRaisesMessage(cs_orders.CsOrderError, "Beam credentials not configured"):
            cs_orders.create_beam_link(cs, self.agent)

    def test_the_sweeper_places_paid_drafts_nobody_has_open(self, create, get, disable):
        cs = self.draft(payment_method="beam_card")
        create.return_value = made("lk_1", cs.total)
        cs_orders.create_beam_link(cs, self.agent)
        get.return_value = state("successful", cs.total)
        out = StringIO()
        call_command("cs_beam_sweep", stdout=out)
        cs.refresh_from_db()
        self.assertEqual(cs.status, "placed")
        self.assertIn(f"{cs.reference} paid and placed", out.getvalue())


# ── Summary and the transfer QR ─────────────────────────────────────────────
class SummaryTests(CsOrderTestCase):
    def test_the_summary_has_the_order_and_how_to_pay(self):
        cs = self.draft()
        text = cs_orders.summary(cs, "en")
        for words in (f"Order #{cs.reference}", "Address: 1 Silom Rd", "Name: Khun Ploy",
                      "1x - Forest Fairy Cake", "+ Congrats sign", "2x - Red Velvet Cookie",
                      "Total Products: 3", "Shipping Cost: ฿ 120", "Total Cost: ฿ 1,560",
                      "/cs/pay/", "K-Bank Account Number: 070-8-50990-6", "cannot be edited 24 hours"):
            self.assertIn(words, text)

    def test_thai_uses_shopsters_thai(self):
        text = cs_orders.summary(self.draft(), "th")
        self.assertIn("ที่อยู่: 1 Silom Rd", text)
        self.assertIn("ยอดที่ชำระ", text)

    def test_a_marketing_order_shows_no_prices(self):
        text = cs_orders.summary(self.draft(tags=["marketing"], payment_method="cash"), "en")
        self.assertNotIn("Total Cost", text)

    def test_the_qr_link_shows_a_png_for_what_is_owed(self):
        cs = self.draft()
        url = cs_orders.transfer_qr_url(cs)
        response = Client().get(url[url.index("/cs/pay/"):])
        self.assertEqual(response["Content-Type"], "image/png")
        self.assertEqual(response["Cache-Control"], "no-store")

    def test_a_forged_qr_link_shows_nothing(self):
        self.draft()
        self.assertEqual(Client().get("/cs/pay/CS000001/qr.png").status_code, 404)

    def test_a_paid_order_has_no_qr(self):
        cs = cs_orders.place(self.draft(), self.agent)
        url = cs_orders.transfer_qr_url(cs)
        self.assertEqual(Client().get(url[url.index("/cs/pay/"):]).status_code, 404)


# ── The JSON API ────────────────────────────────────────────────────────────
class ApiTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)

    def post(self, name, data=None, *args):
        return self.client.post(reverse(f"backoffice:{name}", args=args), json.dumps(data or {}),
                                content_type="application/json")

    def payload(self, **over):
        data = {"customer_name": "Khun Ploy", "phone": "0812345678", "source": "line",
                "chat_url": "https://chat.rollingpinn.com/x",
                "items": [{"product_id": str(self.cookie.id), "qty": 3}],
                "is_delivery": False, "pickup_branch_id": str(self.bio.id),
                "delivery_at": soon().isoformat(), "payment_method": "cash"}
        data.update(over)
        return data

    def test_signed_out_is_sent_to_login(self):
        self.assertEqual(Client().get(reverse("backoffice:cs_options")).status_code, 302)

    def test_options_list_what_the_page_offers(self):
        Driver.objects.create(name="Navee Car")
        body = self.client.get(reverse("backoffice:cs_options")).json()
        self.assertEqual(body["branch"]["name"], "Biohouse CS team")
        self.assertIn("line", [s["code"] for s in body["sources"]])
        self.assertEqual([d["name"] for d in body["drivers"]], ["Navee Car"])
        self.assertEqual({p["name"] for p in body["products"]}, {"Forest Fairy Cake", "Red Velvet Cookie"})
        self.assertNotIn("Biohouse CS team", [b["name"] for b in body["pickup_branches"]])

    def test_products_carry_their_photo_hosted_or_stored(self):
        self.cake.image_url = "https://cdn.test/cake.jpg"
        self.cake.save()
        self.cookie.image_url = "data:image/jpeg;base64,/9j/AAAA"
        self.cookie.save()
        products = {p["name"]: p["image"] for p in self.client.get(reverse("backoffice:cs_options")).json()["products"]}
        self.assertEqual(products["Forest Fairy Cake"], "https://cdn.test/cake.jpg")
        self.assertTrue(products["Red Velvet Cookie"].startswith(
            reverse("backoffice:product_image", args=[self.cookie.id]) + "?v="))

    def test_create_save_and_place(self):
        response = self.post("cs_order_create", self.payload())
        self.assertEqual(response.status_code, 201)
        body = response.json()
        self.assertEqual((body["reference"], body["total"], body["placing_errors"]),
                         ("CS000001", "285.00", []))
        self.assertIn("summary", body)
        body = self.post("cs_order_detail", {"items": [{"product_id": str(self.cookie.id), "qty": 1}]},
                         body["id"]).json()
        self.assertEqual(body["total"], "95.00")
        body = self.post("cs_order_place", None, body["id"]).json()
        self.assertEqual(body["status"], "placed")
        self.assertTrue(body["sale_number"])

    def test_a_refusal_lists_the_reasons(self):
        body = self.post("cs_order_create", self.payload(customer_name="", chat_url="")).json()
        response = self.post("cs_order_place", None, body["id"])
        self.assertEqual(response.status_code, 400)
        self.assertTrue(any("chat link" in e for e in response.json()["errors"]))

    def test_editing_a_placed_order_goes_through_the_same_save(self):
        body = self.post("cs_order_create", self.payload()).json()
        self.post("cs_order_place", None, body["id"])
        body = self.post("cs_order_detail", {"items": [{"product_id": str(self.cookie.id), "qty": 5}]},
                         body["id"]).json()
        self.assertEqual((body["status"], len(body["sale_history"])), ("placed", 1))

    def test_slip_upload_and_view(self):
        body = self.post("cs_order_create", self.payload(payment_method="transfer")).json()
        buf = io.BytesIO()
        Image.new("RGB", (40, 40), "white").save(buf, "PNG")
        buf.seek(0)
        buf.name = "slip.png"
        body = self.client.post(reverse("backoffice:cs_order_slip_upload", args=[body["id"]]),
                                {"slip": buf}).json()
        self.assertEqual(len(body["slips"]), 1)
        image = self.client.get(body["slips"][0]["url"])
        self.assertEqual(image["Content-Type"], "image/jpeg")
        self.assertEqual(body["placing_errors"], [])

    def test_a_non_image_slip_is_refused(self):
        body = self.post("cs_order_create", self.payload(payment_method="transfer")).json()
        bad = io.BytesIO(b"nope")
        bad.name = "slip.pdf"
        response = self.client.post(reverse("backoffice:cs_order_slip_upload", args=[body["id"]]),
                                    {"slip": bad})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(CsSlip.objects.exists())

    def test_customer_lookup_brings_back_earlier_addresses(self):
        self.draft()
        body = self.client.get(reverse("backoffice:cs_customer_lookup"), {"phone": "0812345678"}).json()
        self.assertEqual(body["customer"]["name"], "Khun Ploy")
        self.assertEqual(body["addresses"][0]["address"], "1 Silom Rd")
        self.assertIn("enabled", body["crm"])

    def test_quote_endpoint(self):
        with mock.patch("bravepos.lalamove.quote", return_value=Decimal("98")):
            body = self.post("cs_delivery_quote", {"lat": "13.7", "lng": "100.5", "vehicle": "bike"}).json()
        self.assertEqual(body, {"quote": "98.00", "fee": "111.00"})

    def test_cancel_and_fulfil(self):
        body = self.post("cs_order_create", self.payload()).json()
        self.post("cs_order_place", None, body["id"])
        self.assertEqual(self.post("cs_order_fulfil", None, body["id"]).json()["status"], "fulfilled")
        other = self.post("cs_order_create", self.payload()).json()
        self.assertEqual(self.post("cs_order_cancel", None, other["id"]).json()["status"], "cancelled")

    def test_limited_roles_are_kept_out(self):
        from bravepos.tests.test_user_management_and_audit import make_user
        viewer = make_user(username="v", email="v@example.com", role="viewer")
        client = Client()
        sign_in(client, viewer)
        response = client.get(reverse("backoffice:cs_options"))
        self.assertNotEqual(response.status_code, 200)


# ── The page ────────────────────────────────────────────────────────────────
class PageTests(CsOrderTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.agent)

    def test_the_page_loads_with_its_script(self):
        response = self.client.get(reverse("backoffice:cs_take_order"))
        self.assertContains(response, "Take order")
        self.assertContains(response, "/backoffice/cs/api")
        self.assertContains(response, "let orderId = '';")

    def test_an_existing_order_opens_with_its_id(self):
        cs = self.draft()
        response = self.client.get(reverse("backoffice:cs_take_order_edit", args=[cs.id]))
        from django.utils.html import escapejs
        self.assertContains(response, f"let orderId = '{escapejs(str(cs.id))}';")

    def test_an_unknown_order_is_a_404(self):
        import uuid
        self.assertEqual(self.client.get(reverse("backoffice:cs_take_order_edit",
                                                 args=[uuid.uuid4()])).status_code, 404)

    def test_the_sidebar_offers_it(self):
        self.assertContains(self.client.get(reverse("backoffice:cs_take_order")),
                            'href="/backoffice/cs/take-order"')
