"""The PEAK receipt link in Grab / SilomPOS calendar events, now a backoffice page.

Run:
    python manage.py test bravepos.tests.test_calendar_peak_receipt \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import json
from unittest import mock

import httpx
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from bravepos.tests.test_user_management_and_audit import make_user, sign_in

BASE = "https://shopify-app.example"
URL = reverse("backoffice:calendar_peak_receipt", args=["GF-123"]) + "?event_id=ev1&platform=grab"
FORM = {"name": "ACME Co", "tax_id": "0105555123456", "registered_address": "1 Silom",
        "registered_country": "Thailand", "registered_province": "Bangkok",
        "registered_city": "Silom", "registered_district": "Bang Rak",
        "registered_postal_code": "10500"}


def reply(status=200, body=None):
    response = mock.Mock(status_code=status)
    response.json.return_value = body if body is not None else {"url": f"{BASE}/peak/receipt/progress/GF-123/"}
    return response


@override_settings(SHOPIFY_APP_BASE_URL=BASE, SHOPIFY_PEAK_RECEIPT_KEY="secret")
class CalendarPeakReceiptTests(TestCase):
    def setUp(self):
        self.staff = make_user(username="ops", email="ops@example.com", role="cashier")
        sign_in(self.client, self.staff)

    def test_signed_out_goes_to_login(self):
        # A fresh client: Client.logout() can't handle UUID-keyed Staff.
        response = Client().get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("backoffice:login"), response["Location"])

    def test_the_form_shows_for_a_calendar_link(self):
        response = self.client.get(URL)
        self.assertContains(response, "Buyer on the tax invoice")
        self.assertContains(response, "GF-123")

    def test_a_link_without_a_known_platform_is_refused(self):
        response = self.client.get(reverse("backoffice:calendar_peak_receipt", args=["GF-123"]))
        self.assertContains(response, "not a PEAK receipt link")
        self.assertNotContains(response, "Create PEAK receipt</button>")

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_submitting_sends_the_details_and_who_asked_then_redirects(self, post):
        post.return_value = reply()
        response = self.client.post(URL, FORM)
        self.assertRedirects(response, f"{BASE}/peak/receipt/progress/GF-123/",
                             fetch_redirect_response=False)
        url, = post.call_args.args
        kwargs = post.call_args.kwargs
        self.assertEqual(url, f"{BASE}/peak/create-receipt/GF-123/")
        self.assertEqual(kwargs["headers"], {"X-API-Key": "secret"})
        body = kwargs["json"]
        self.assertEqual(json.loads(body["params"][0]), {"event_id": "ev1", "platform": "grab"})
        self.assertEqual((body["name"], body["tax_id"]), ("ACME Co", "0105555123456"))
        self.assertEqual((body["requested_by_name"], body["requested_by_email"]),
                         (self.staff.name, "ops@example.com"))

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_a_bad_tax_id_is_refused_before_anything_is_sent(self, post):
        response = self.client.post(URL, dict(FORM, tax_id="12345"))
        self.assertContains(response, "A tax ID is 13 digits.")
        post.assert_not_called()

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_a_refusal_is_shown_and_the_form_kept(self, post):
        post.return_value = reply(401, {"error": "invalid or missing X-API-Key"})
        response = self.client.post(URL, FORM)
        self.assertContains(response, "refused this (401: invalid or missing X-API-Key)")
        self.assertContains(response, 'value="ACME Co"')

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_the_service_being_down_is_shown(self, post):
        post.side_effect = httpx.ConnectError("down")
        response = self.client.post(URL, FORM)
        self.assertContains(response, "Could not reach the receipt service")

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_a_redirect_elsewhere_is_never_followed(self, post):
        post.return_value = reply(body={"url": "https://evil.example/x"})
        response = self.client.post(URL, FORM)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "unexpected address")

    @override_settings(SHOPIFY_PEAK_RECEIPT_KEY="")
    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_without_the_key_nothing_is_sent(self, post):
        response = self.client.post(URL, FORM)
        self.assertContains(response, "not configured yet")
        post.assert_not_called()


@override_settings(SHOPIFY_APP_BASE_URL=BASE, SHOPIFY_PEAK_RECEIPT_KEY="secret")
class EveryRoleMayUseItTests(TestCase):
    """Anyone with backoffice access, as with Shopster access before."""

    @mock.patch("backoffice.calendar_peak_views.httpx.post")
    def test_every_limited_role_can_open_and_submit(self, post):
        post.return_value = reply()
        for role in ("viewer", "packer", "logistic", "stock_supervisor"):
            with self.subTest(role=role):
                staff = make_user(username=role, email=f"{role}@example.com", role=role)
                client = Client()
                sign_in(client, staff)
                self.assertContains(client.get(URL), "Buyer on the tax invoice")
                self.assertEqual(client.post(URL, FORM).status_code, 302)
