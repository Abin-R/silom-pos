"""Shipping distance and duration on CS deliveries, as Shopster kept them
(bravepos.distance; owner, 2026-12-14).

Run:
    python manage.py test bravepos.tests.test_cs_distance --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from unittest import mock

from django.test import override_settings

from bravepos import cs_orders, distance
from bravepos.tests.test_cs_orders import CsOrderTestCase


def google(metres, seconds, status="OK"):
    answer = mock.Mock()
    answer.json.return_value = {"rows": [{"elements": [
        {"status": status, "distance": {"value": metres}, "duration": {"value": seconds}}]}]}
    return answer


@override_settings(GOOGLE_MAPS_BROWSER_KEY="test-key")
class MeasureTests(CsOrderTestCase):
    @mock.patch("bravepos.distance.httpx.get", return_value=google(6438, 1140))
    def test_metres_and_minutes_with_shopsters_buffer(self, get):
        self.assertEqual(distance.measure("13.7466", "100.5393", "bike"), (6438, 19 + 40))
        self.assertEqual(distance.measure("13.7466", "100.5393", "car"), (6438, 19 + 45))
        self.assertEqual(get.call_args.kwargs["params"]["destinations"], "13.7466,100.5393")

    @mock.patch("bravepos.distance.httpx.get", return_value=google(0, 0, status="ZERO_RESULTS"))
    def test_no_route_measures_nothing(self, get):
        self.assertEqual(distance.measure("1", "2"), (None, None))

    @mock.patch("bravepos.distance.httpx.get", side_effect=Exception("timeout"))
    def test_google_down_still_saves_the_order(self, get):
        cs = self.draft()
        self.assertIsNone(cs.shipping_distance)
        self.assertEqual(cs.address, "1 Silom Rd")

    @mock.patch("bravepos.distance.measure", return_value=(6438, 59))
    def test_measured_when_the_pin_or_vehicle_changes_only(self, measure):
        cs = self.draft()
        self.assertEqual((cs.shipping_distance, cs.shipping_duration), (6438, 59))
        cs = cs_orders.save_draft({"internal_note": "gate B"}, self.agent, cs=cs)
        self.assertEqual(measure.call_count, 1)                  # same pin: not asked again
        cs_orders.save_draft({"vehicle": "car"}, self.agent, cs=cs)
        cs_orders.save_draft({"lat": "13.75", "lng": "100.54"}, self.agent, cs=cs)
        self.assertEqual(measure.call_count, 3)

    @mock.patch("bravepos.distance.measure", return_value=(6438, 59))
    def test_a_pickup_has_none_and_the_summary_shows_it_for_a_delivery(self, measure):
        cs = self.draft()
        text = cs_orders.logistics_summary(cs)["text"]
        self.assertIn("Shipping distance: 6.438km", text)
        self.assertIn("Shipping duration: 59 min", text)
        cs = cs_orders.save_draft({"is_delivery": False, "pickup_branch_id": str(self.bio.id)}, self.agent, cs=cs)
        self.assertEqual((cs.shipping_distance, cs.shipping_duration), (None, None))


class NoKeyTests(CsOrderTestCase):
    @mock.patch("bravepos.distance.httpx.get")
    def test_without_a_key_google_is_never_asked(self, get):
        with override_settings(GOOGLE_MAPS_BROWSER_KEY=""):
            self.draft()
        get.assert_not_called()
