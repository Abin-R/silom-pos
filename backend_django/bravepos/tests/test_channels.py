"""Creating BravePOS products on Grab and TikTok Shop (bravepos.channels).

Grab and TikTok are faked at their client objects: the tests assert on what
would have been sent and on what is recorded and shown afterwards.

Run:
    python manage.py test bravepos.tests.test_channels --settings=bravepos_api.settings_test
"""
from __future__ import annotations

import base64
import datetime
import io
from decimal import Decimal
from io import StringIO
from unittest import mock

from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from bravepos import channels
from bravepos.models import AddOn, AddOnCategory, Branch, ChannelListing, Product
from bravepos.tests.test_user_management_and_audit import make_user, sign_in


def photo(side=512):
    out = io.BytesIO()
    Image.new("RGB", (side, side), (200, 120, 80)).save(out, "JPEG")
    return "data:image/jpeg;base64," + base64.b64encode(out.getvalue()).decode()


class FakeGrab:
    def __init__(self, refuse_item_once=None):
        self.calls = []
        self.refuse_item_once = refuse_item_once

    def call(self, method, path, what, body=None):
        self.calls.append((method, path, body))
        if path == "/v2/menu":
            return {"categories": [{"categoryID": "CAT1"}], "sellingTimes": [{"sellingTimeID": "ST1"}]}
        if path == "/v2/modifier-groups":
            return {"modifierGroupID": f"MG{sum(1 for c in self.calls if c[1] == path)}"}
        if path == "/v2/upload-file":
            return {"url": "https://grab.test/photo.jpg"}
        if path == "/v2/upsert-item":
            if self.refuse_item_once:
                message, self.refuse_item_once = self.refuse_item_once, None
                raise channels.PushError(message)
            return {"itemID": "THITE1"}
        return {}

    def sent(self, path):
        return [body for _, p, body in self.calls if p == path]


class FakeTikTok:
    def __init__(self):
        self.calls = []

    def call(self, method, path, what, body=None, files=None):
        self.calls.append((path, body, files))
        if path.endswith("/images/upload"):
            return {"uri": "tos-photo"}
        return {"product_id": "1731", "skus": [{"id": "1732"}]}


class ChannelTestCase(TestCase):
    def setUp(self):
        self.silom = Branch.objects.create(name="Silom", grab_merchant_id="3-SILOM")
        self.bio = Branch.objects.create(name="BIO HOUSE")
        self.cs = Branch.objects.create(name="Biohouse CS team", is_cs=True)
        self.cake = {b: Product.objects.create(branch=b, name="Forest Fairy Cake", price=Decimal("1200"),
                                               image_url=photo())
                     for b in (self.silom, self.bio, self.cs)}
        self.admin = make_user(username="owner", email="owner@example.com", role="admin")


class AskingTests(ChannelTestCase):
    def test_ticks_queue_the_grab_branch_copy_and_the_cs_copy_for_tiktok(self):
        queued, problems = channels.request(self.cake[self.bio], [str(self.silom.id)], True, self.admin)
        self.assertEqual((queued, problems), (["Grab at Silom", "TikTok Shop"], []))
        rows = {(l.channel, l.product.branch.name, l.status) for l in ChannelListing.objects.all()}
        self.assertEqual(rows, {("grab", "Silom", "pending"), ("tiktok", "Biohouse CS team", "pending")})

    def test_asking_twice_does_not_queue_twice(self):
        channels.request(self.cake[self.bio], [], True, self.admin)
        queued, problems = channels.request(self.cake[self.silom], [], True, self.admin)
        self.assertEqual(queued, [])
        self.assertIn("already waiting", problems[0])

    def test_a_failed_one_is_sent_again(self):
        channels.request(self.cake[self.bio], [], True, self.admin)
        ChannelListing.objects.update(status="failed", error="boom")
        queued, _ = channels.request(self.cake[self.bio], [], True, self.admin)
        self.assertEqual(queued, ["TikTok Shop"])
        self.assertEqual(ChannelListing.objects.get().status, "pending")

    def test_a_photo_too_small_is_refused_before_anything_is_sent(self):
        Product.objects.filter(name="Forest Fairy Cake").update(image_url=photo(200))
        queued, problems = channels.request(self.cake[self.bio], [str(self.silom.id)], True, self.admin)
        self.assertEqual(queued, [])
        self.assertIn("200 × 200", problems[0])
        self.assertFalse(ChannelListing.objects.exists())

    def test_tiktok_needs_a_photo_but_grab_does_not(self):
        Product.objects.filter(name="Forest Fairy Cake").update(image_url="")
        queued, problems = channels.request(self.cake[self.bio], [str(self.silom.id)], True, self.admin)
        self.assertEqual(queued, ["Grab at Silom"])
        self.assertIn("TikTok needs a photo", problems[0])

    def test_a_branch_without_the_product_is_named(self):
        self.cake[self.silom].delete()
        _, problems = channels.request(self.cake[self.bio], [str(self.silom.id)], False, self.admin)
        self.assertEqual(problems, ["Silom has no product called “Forest Fairy Cake”."])


@mock.patch("bravepos.channels.translate", side_effect=lambda texts, target="zh": [f"zh:{t}" for t in texts])
class GrabTests(ChannelTestCase):
    def test_the_item_with_its_add_ons_as_modifier_groups(self, _translate):
        size = AddOnCategory.objects.create(branch=self.silom, name="Size", min_select=1, max_select=1)
        extras = AddOnCategory.objects.create(branch=self.silom, name="Extras", order=1)   # no limit
        size.add_ons.add(AddOn.objects.create(branch=self.silom, name="1 lb", price=0),
                         AddOn.objects.create(branch=self.silom, name="2 lb", price=Decimal("450")))
        extras.add_ons.add(AddOn.objects.create(branch=self.silom, name="Candle", price=Decimal("20")),
                           AddOn.objects.create(branch=self.silom, name="Card", price=Decimal("30")))
        size.products.add(self.cake[self.silom])
        extras.products.add(self.cake[self.silom])
        grab = FakeGrab()
        ids, notes = channels.push_grab(self.cake[self.silom], client=grab)
        self.assertEqual(ids, {"item": "THITE1"})
        groups = [b["modifierGroup"] for b in grab.sent("/v2/modifier-groups")]
        self.assertEqual([(g["modifierGroupName"], g["selectionRangeMin"], g["selectionRangeMax"]) for g in groups],
                         [("Size", 1, 1), ("Extras", 0, 2)])
        self.assertEqual([m["priceInMin"] for m in groups[0]["modifiers"]], [0, 45000])
        item = grab.sent("/v2/upsert-item")[0]["item"]
        self.assertEqual((item["itemName"], item["priceInMin"]), ("Forest Fairy Cake", 120000))
        self.assertEqual(item["nameTranslation"]["translation"], {"en": "Forest Fairy Cake", "zh": "zh:Forest Fairy Cake"})
        self.assertEqual(item["imageURLs"], ["https://grab.test/photo.jpg"])
        self.assertEqual([b["modifierGroupID"] for b in grab.sent("/v2/item-modifier-groups")], ["MG1", "MG2"])

    def test_another_language_grab_asks_for_is_added_once(self, _translate):
        grab = FakeGrab(refuse_item_once="Grab refused the item: en: ok; th: Item nameTranslation is empty (400)")
        ids, notes = channels.push_grab(self.cake[self.silom], client=grab)
        self.assertEqual(ids["item"], "THITE1")
        second = grab.sent("/v2/upsert-item")[1]["item"]["nameTranslation"]["translation"]
        self.assertEqual(second["th"], "Forest Fairy Cake")
        self.assertTrue(any("th" in n for n in notes))

    def test_without_a_translation_the_english_is_sent_and_said(self, translate):
        translate.side_effect = None
        translate.return_value = None
        grab = FakeGrab()
        _, notes = channels.push_grab(self.cake[self.silom], client=grab)
        item = grab.sent("/v2/upsert-item")[0]["item"]
        self.assertEqual(item["nameTranslation"]["translation"]["zh"], "Forest Fairy Cake")
        self.assertIn("Chinese name sent in English", notes[0])


class GrabPortalTests(TestCase):
    def portal(self, *responses):
        http = mock.Mock()
        http.request.side_effect = list(responses)
        return channels.GrabPortal("3-X", cookie="a=1; mexusers_authn_token_jti=jti", http=http)

    def test_a_204_with_no_body_is_success(self):
        self.assertEqual(self.portal(mock.Mock(status_code=204, content=b"")).call("POST", "/p", "x"), {})

    def test_the_csrf_header_comes_from_the_session_cookie(self):
        self.assertEqual(self.portal().headers["x-csrf-token"], "jti")

    def test_an_archived_item_is_a_refusal_with_grabs_reason(self):
        response = mock.Mock(status_code=409, content=b"x")
        response.json.return_value = {"target": "ItemIsArchived", "message": "Item is archived"}
        with self.assertRaisesMessage(channels.PushError, "Item is archived (409)"):
            self.portal(response).call("POST", "/p", "attaching")


class GrabReasonTests(TestCase):
    def test_a_translation_error_is_spelled_out(self):
        response = mock.Mock(status_code=400)
        response.json.return_value = {"target": "TranslationValidationError", "message":
            '[{"language":"zh","target":"EmptyItemNameTranslation","message":"Item nameTranslation is empty"}]'}
        self.assertEqual(channels._grab_reason(response), "zh: Item nameTranslation is empty (400)")


class TikTokTests(ChannelTestCase):
    def test_a_draft_with_one_sku(self):
        tiktok = FakeTikTok()
        ids, notes = channels.push_tiktok(self.cake[self.cs], client=tiktok)
        self.assertEqual(ids, {"item": "1731", "sku": "1732"})
        product = tiktok.calls[1][1]
        self.assertEqual(product["save_mode"], "AS_DRAFT")
        self.assertEqual(product["main_images"], [{"uri": "tos-photo"}])
        self.assertEqual(product["skus"][0]["price"], {"amount": "1200.00", "currency": "THB"})
        self.assertGreaterEqual(len(product["title"]), 25)
        self.assertTrue(product["title"].startswith("Forest Fairy Cake Forest"))

    @override_settings(TIKTOKSHOP_APP_KEY="k", TIKTOKSHOP_APP_SECRET="s", TIKTOKSHOP_SHOP_ID="1",
                       TIKTOKSHOP_SHOP_CIPHER="c", TIKTOKSHOP_REFRESH_TOKEN="r")
    def test_requests_are_signed_without_the_token_or_sign(self):
        client = channels.TikTokShop(http=mock.Mock())
        params = {"timestamp": "1", "app_key": "k", "sign": "x", "access_token": "t"}
        import hashlib, hmac
        expected = hmac.new(b"s", b"s/p" + b"app_keyktimestamp1" + b"{}" + b"s", hashlib.sha256).hexdigest()
        self.assertEqual(client.sign("/p", params, "{}"), expected)

    def test_tiktok_not_set_up_is_a_clear_failure(self):
        with self.assertRaisesMessage(channels.PushError, "TikTok Shop is not set up"):
            channels.TikTokShop()


class CronTests(ChannelTestCase):
    def test_pending_ones_are_created_and_recorded(self):
        channels.request(self.cake[self.bio], [str(self.silom.id)], True, self.admin)
        with mock.patch("bravepos.channels.push_grab", return_value=({"item": "THITE1"}, ["note"])), \
                mock.patch("bravepos.channels.push_tiktok",
                           side_effect=channels.PushError("TikTok Shop refused the product: bad title (code 1)")):
            out, err = StringIO(), StringIO()
            call_command("push_channel_listings", stdout=out, stderr=err)
        grab = ChannelListing.objects.get(channel="grab")
        tiktok = ChannelListing.objects.get(channel="tiktok")
        self.assertEqual((grab.status, grab.external_id, grab.attempts), ("done", "THITE1", 1))
        self.assertEqual((tiktok.status, tiktok.error), ("failed", "TikTok Shop refused the product: bad title (code 1)"))
        self.assertIn("created Grab", out.getvalue())
        self.assertIn("FAILED TikTok", err.getvalue())

    def test_one_left_sending_by_a_crash_is_failed_with_a_warning(self):
        listing = ChannelListing.objects.create(channel="grab", product=self.cake[self.silom], status="running")
        ChannelListing.objects.filter(pk=listing.pk).update(updated_at=timezone.now() - datetime.timedelta(hours=1))
        channels.run_pending()
        listing.refresh_from_db()
        self.assertEqual(listing.status, "failed")
        self.assertIn("may be created twice", listing.error)


class PageTests(ChannelTestCase):
    def setUp(self):
        super().setUp()
        self.client = Client()
        sign_in(self.client, self.admin)

    def test_the_tab_shows_each_channel_and_its_state(self):
        ChannelListing.objects.create(channel="tiktok", product=self.cake[self.cs], status="failed",
                                      error="TikTok Shop refused the photo: too small (code 9)")
        page = self.client.get(reverse("backoffice:product_detail", args=[self.cake[self.bio].id]))
        self.assertContains(page, "Grab · Silom")
        self.assertContains(page, "refused the photo: too small")
        self.assertContains(page, "Retry")

    def test_ticking_and_saving_queues_and_retry_resends(self):
        url = reverse("backoffice:product_channels", args=[self.cake[self.bio].id])
        response = self.client.post(url, {"grab_branch": [str(self.silom.id)]})
        self.assertRedirects(response, reverse("backoffice:product_detail", args=[self.cake[self.bio].id]) + "#channels",
                             fetch_redirect_response=False)
        listing = ChannelListing.objects.get()
        ChannelListing.objects.update(status="failed", error="x")
        self.client.post(url, {"retry": str(listing.id)})
        self.assertEqual(ChannelListing.objects.get().status, "pending")
