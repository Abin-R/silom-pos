"""Create BravePOS products on Grab and TikTok Shop (decided 2026-12-03, P13).

Ticking a channel on the product form's Sales channels tab queues a
:class:`~bravepos.models.ChannelListing`; the ``push_channel_listings`` cron
(every minute) creates the item and records what happened.  **Create only**:
price, name and menu changes afterwards stay manual on Grab and TikTok.

Unlike instamator, a failure is never silent.  The listing shows the channel's
own reason ("Item nameTranslation is empty", a refused image, an expired
session) on the product, and **Retry** queues it again.  The photo is checked
before anything is sent.

Grab
----
Created through Grab's *merchant portal* API (the one merchant.grab.com uses,
not the GrabFood partner API), signed in with the session shopify_django_app's
``grab_token`` cron keeps fresh in ``home_grabtoken`` on the shared DB — the
same calls instamator made:

1. one modifier group per add-on category the product has at that branch
   (same minimum and maximum picks, add-on prices as modifier prices);
2. the photo, uploaded;
3. the item, in the menu's first category and selling time (staff move it in
   the portal, as with instamator);
4. the modifier groups attached in order.

Grab refuses an item without an English and a Chinese name (tested
2026-12-04 on outlet 3-C36HR63DE3WBVT; instamator found the same on
3-C7JECZBXGBADAA), so both are always sent: the Chinese machine-translated
with ``GOOGLE_TRANSLATE_API_KEY``, or the English text when no key is set.
If Grab asks for another language, its error names it and the item is sent
once more with that language added.  A 512 px photo — the size BravePOS stores
— was accepted in the same test.

TikTok Shop
-----------
Created as a **draft** through the TikTok Shop Partner API, as instamator did:
category 820368 (cakes and bakery), the shop's warehouse, one SKU at the
product's price, the title padded to TikTok's 25-character minimum by
repeating the name.  Staff check and publish it in Seller Center.  Add-ons are
not sent to TikTok.  The listing keeps the product and SKU ids; the TikTok
order importer maps a SKU to the product through it.
"""
from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import io
import json
import logging
import re
import time
from decimal import Decimal

import httpx
from django.conf import settings
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from PIL import Image, UnidentifiedImageError

from . import images
from .models import AddOnCategory, Branch, ChannelListing, Product

logger = logging.getLogger("bravepos")

TIMEOUT = 60
STALE_RUNNING = datetime.timedelta(minutes=15)

GRAB_API = "https://api.grab.com/food/merchant"
GRAB_MERCHANT_GROUP_ID = "THMG20210215070621030458"
GRAB_LANGUAGES = ("en", "zh")

TIKTOK_API = "https://open-api.tiktokglobalshop.com"
TIKTOK_AUTH = "https://auth.tiktok-shops.com/api/v2/token/refresh"
TIKTOK_VERSION = "202309"
TIKTOK_CATEGORY_ID = "820368"            # เค้กและขนมอบ (cakes and bakery)
TIKTOK_WAREHOUSE_ID = "7119423315332105990"
TIKTOK_TITLE_MIN = 25
TIKTOK_TOKEN_CACHE_KEY = "tiktokshop_access_token"
TIKTOK_TOKEN_EXPIRED = 105002

# The photo.  TikTok's floor is 300 × 300; Grab took 512 × 512 (its own
# guideline recommends 800, which is not enforced).  Sent as a square JPEG at
# most IMAGE_MAX_SIDE across: Grab crops to square anyway.
IMAGE_MIN_SIDE = 300
IMAGE_MAX_SIDE = 1600
IMAGE_MAX_BYTES = 5 * 1024 * 1024


class PushError(Exception):
    """The item was not created.  The message is shown to staff as is."""


# ── Which Grab store an ID is ────────────────────────────────────────────────
# A Grab merchant ID: a digit, a dash, then 14 capitals or digits
# ("3-C7JDEBAWAVLATE").  Checked before Grab is asked, so a pasted store name
# or a stray character is caught without a call.
GRAB_MERCHANT_ID_RE = re.compile(r"^\d-[A-Z0-9]{14}$")


def grab_store(merchant_id, portal=None):
    """The Grab store ``merchant_id`` is, as Grab describes it:
    ``{"id", "name", "status", "address"}``, or None when Grab has no such store
    on this account.  Raises PushError when Grab cannot be asked (unreachable,
    or the shared sign-in has expired): the caller decides whether that blocks.

    The branch form uses it to refuse an ID Grab does not know and to show the
    store's name, so linking the wrong outlet is visible at once (there is no
    hardcoded list of outlets: a new Grab store needs no code change)."""
    portal = portal or GrabPortal(merchant_id)
    try:
        response = portal.http.request("GET", GRAB_API + "/v2/merchants", headers=portal.headers)
    except httpx.HTTPError as exc:
        raise PushError(f"Could not reach Grab: {exc}")
    if response.status_code in (401, 403):
        raise PushError("Grab refused the session. The Grab sign-in kept by "
                        "shopify_django_app may have expired.")
    # An ID that is not a store on this account: Grab answers 400 "get merchant
    # outlet profile fail" (seen 2026-12-18); a 404 would mean the same.
    if response.status_code in (400, 404):
        return None
    if not 200 <= response.status_code < 300:
        raise PushError(f"Grab could not look up the store: {_grab_reason(response)}")
    try:
        merchant = (response.json() or {}).get("merchant") or {}
    except ValueError:
        raise PushError("Grab answered the store lookup with something unreadable.")
    if (merchant.get("ID") or "").upper() != merchant_id.upper():
        return None
    return {"id": merchant.get("ID"), "name": merchant.get("name") or "",
            "status": merchant.get("status") or "", "address": merchant.get("address") or ""}


# ── Asking ───────────────────────────────────────────────────────────────────
def grab_branches():
    """Branches linked to a Grab outlet: one Grab tick each."""
    return Branch.objects.filter(active=True).exclude(grab_merchant_id="").order_by("name")


def _copy_at(product, branch):
    if product.branch_id == branch.id:
        return product
    return Product.objects.filter(branch=branch, name__iexact=product.name, active=True).first()


def tiktok_product(product):
    """The row a TikTok item sells: the CS branch's copy, because TikTok orders
    are taken as CS orders.  Without a CS branch, the product itself."""
    cs = Branch.objects.filter(is_cs=True, active=True).first()
    return _copy_at(product, cs) if cs else product


def listings_for(product):
    """Every listing of this product's name, at any branch."""
    return (ChannelListing.objects.filter(product__name__iexact=product.name)
            .select_related("product", "product__branch").order_by("channel", "product__branch__name"))


def precheck(product, channel):
    """What stops ``product`` going to ``channel`` before anything is sent."""
    problems = []
    if product.price is None or Decimal(product.price) <= 0:
        problems.append("It has no price.")
    if not (product.image_url or product.image_base64):
        if channel == "tiktok":
            problems.append("TikTok needs a photo; add one first.")
        return problems
    try:
        prepare_image(product)
    except PushError as exc:
        problems.append(str(exc))
    return problems


def request(product, grab_branch_ids, tiktok, staff):
    """Queue ``product`` for Grab at each of ``grab_branch_ids`` and/or TikTok.
    Returns ``(queued, problems)``, both lists of sentences for the page."""
    who = getattr(staff, "name", "") or ""
    queued, problems = [], []
    targets = []
    linked = {str(b.id): b for b in grab_branches()}
    for branch_id in grab_branch_ids:
        branch = linked.get(str(branch_id))
        if branch is None:
            problems.append("That branch is not linked to a Grab outlet.")
            continue
        copy = _copy_at(product, branch)
        if copy is None:
            problems.append(f"{branch.name} has no product called “{product.name}”.")
            continue
        targets.append(("grab", copy, f"Grab at {branch.name}"))
    if tiktok:
        copy = tiktok_product(product)
        if copy is None:
            problems.append(f"The CS branch has no product called “{product.name}”, so TikTok "
                            f"orders could not be taken for it.")
        else:
            targets.append(("tiktok", copy, "TikTok Shop"))
    for channel, copy, label in targets:
        found = precheck(copy, channel)
        if found:
            problems.append(f"{label}: " + " ".join(found))
            continue
        # Any listing counts, imported ones included: that product is already
        # on the channel, and ticking again must not create it twice.
        listing = ChannelListing.objects.filter(channel=channel, product=copy).order_by("created_at").first()
        made = listing is None
        if made:
            listing = ChannelListing.objects.create(channel=channel, product=copy, requested_by=who)
        if made:
            queued.append(label)
        elif listing.status == "failed":
            retry(listing, staff)
            queued.append(label)
        else:
            problems.append(f"{label}: already {listing.get_status_display().lower()}.")
    return queued, problems


def retry(listing, staff=None):
    """Send a failed listing again."""
    updated = ChannelListing.objects.filter(pk=listing.pk, status="failed").update(
        status="pending", error="", requested_by=getattr(staff, "name", "") or listing.requested_by,
        updated_at=timezone.now())
    return bool(updated)


# ── Sending (the cron) ───────────────────────────────────────────────────────
def run_pending(limit=10, *, grab=None, tiktok=None):
    """Create whatever is waiting.  Returns ``[(listing, ok, message)]``."""
    now = timezone.now()
    # A row left "sending" by a crash may or may not exist on the channel now.
    ChannelListing.objects.filter(status="running", updated_at__lt=now - STALE_RUNNING).update(
        status="failed", updated_at=now,
        error="Interrupted while sending. Check the channel for the item before retrying, "
              "or it may be created twice.")
    results = []
    for pk in list(ChannelListing.objects.filter(status="pending")
                   .order_by("created_at").values_list("pk", flat=True)[:limit]):
        with transaction.atomic():
            won = ChannelListing.objects.filter(pk=pk, status="pending").update(
                status="running", updated_at=timezone.now())
        if not won:
            continue
        listing = ChannelListing.objects.select_related("product", "product__branch").get(pk=pk)
        listing.attempts += 1
        try:
            if listing.channel == "grab":
                ids, notes = push_grab(listing.product, client=grab)
            else:
                ids, notes = push_tiktok(listing.product, client=tiktok)
        except PushError as exc:
            listing.status, listing.error = "failed", str(exc)
        except Exception as exc:  # noqa: BLE001 — anything else is a failed push, not a dead cron
            logger.exception("channel push %s failed", pk)
            listing.status, listing.error = "failed", f"Unexpected error: {exc}"
        else:
            listing.status, listing.error = "done", ""
            listing.external_id = ids.get("item", "")
            listing.external_sku_id = ids.get("sku", "")
            listing.notes = " ".join(notes)
        listing.finished_at = timezone.now()
        listing.save()
        results.append((listing, listing.status == "done", listing.error or listing.notes))
    return results


# ── The photo ────────────────────────────────────────────────────────────────
def _image_bytes(product):
    raw = product.image_url or product.image_base64 or ""
    decoded = images.decode(raw)
    if decoded is not None:
        return decoded[0]
    if raw.startswith("http"):
        try:
            response = httpx.get(raw, timeout=TIMEOUT, follow_redirects=True)
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise PushError(f"The photo could not be downloaded ({exc}).")
        return response.content
    raise PushError("The photo could not be read.")


def prepare_image(product):
    """The product photo as a square JPEG for the channels, or PushError."""
    try:
        img = Image.open(io.BytesIO(_image_bytes(product)))
        img.load()
    except (UnidentifiedImageError, OSError):
        raise PushError("The photo is not an image the channels accept; upload a JPEG or PNG.")
    side = min(img.size)
    if side < IMAGE_MIN_SIDE:
        raise PushError(f"The photo is {img.width} × {img.height}; Grab and TikTok need at least "
                        f"{IMAGE_MIN_SIDE} × {IMAGE_MIN_SIDE}. Upload a bigger one.")
    img = img.convert("RGB").crop(((img.width - side) // 2, (img.height - side) // 2,
                                   (img.width + side) // 2, (img.height + side) // 2))
    if side > IMAGE_MAX_SIDE:
        img = img.resize((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    if out.tell() > IMAGE_MAX_BYTES:
        raise PushError("The photo is too large even after compressing; upload a smaller one.")
    return out.getvalue()


# ── Grab ─────────────────────────────────────────────────────────────────────
def translate(texts, target="zh"):
    """Machine translations of ``texts``, or ``None`` when there is no key or
    the translation service fails (the caller then sends the English)."""
    key = getattr(settings, "GOOGLE_TRANSLATE_API_KEY", "")
    texts = [t for t in texts if t]
    if not key or not texts:
        return None
    try:
        response = httpx.post("https://translation.googleapis.com/language/translate/v2",
                              params={"key": key}, json={"q": texts, "target": target, "format": "text"},
                              timeout=TIMEOUT)
        response.raise_for_status()
        return [t["translatedText"] for t in response.json()["data"]["translations"]]
    except (httpx.HTTPError, KeyError, ValueError) as exc:
        logger.warning("translation to %s failed: %s", target, exc)
        return None


class GrabPortal:
    """Grab's merchant-portal API for one outlet, signed in with the shared
    session.  ``post``/``get``/``put`` return the JSON or raise PushError."""

    def __init__(self, merchant_id, cookie=None, http=None):
        cookie = cookie if cookie is not None else self._session_cookie()
        jar = dict(p.strip().split("=", 1) for p in cookie.split(";") if "=" in p)
        self.http = http or httpx.Client(timeout=TIMEOUT)
        self.headers = {
            "User-Agent": "Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Accept": "application/json", "Accept-Language": "en", "Cookie": cookie,
            "requestSource": "troyPortal", "merchantID": merchant_id,
            "merchantGroupID": GRAB_MERCHANT_GROUP_ID,
            "Origin": "https://merchant.grab.com", "Referer": "https://merchant.grab.com/",
            # Grab refuses writes unless this matches the session's cookie.
            "x-csrf-token": jar.get("mexusers_authn_token_jti", ""),
        }

    @staticmethod
    def _session_cookie():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT grab_xsrf_token FROM home_grabtoken ORDER BY created_at DESC LIMIT 1")
                row = cursor.fetchone()
        except DatabaseError:
            row = None
        if not row or not row[0]:
            raise PushError("No Grab session: shopify_django_app's grab_token job keeps it in "
                            "home_grabtoken, and it is missing.")
        return row[0]

    def call(self, method, path, what, body=None):
        try:
            response = self.http.request(method, GRAB_API + path, headers=self.headers, json=body)
        except httpx.HTTPError as exc:
            raise PushError(f"Could not reach Grab ({what}): {exc}")
        if response.status_code in (401, 403):
            raise PushError(f"Grab refused the session ({what}, {response.status_code}). The Grab "
                            f"sign-in kept by shopify_django_app may have expired.")
        # Grab answers some writes with 204 and no body (the add-on group
        # "proof", seen 2026-12-04), so any 2xx is success.
        if not 200 <= response.status_code < 300:
            raise PushError(f"Grab refused {what}: {_grab_reason(response)}")
        try:
            return response.json() if response.content else {}
        except ValueError:
            raise PushError(f"Grab answered {what} with something unreadable.")


def _grab_reason(response):
    try:
        data = response.json()
    except ValueError:
        return f"{response.status_code} {response.text[:200]}"
    message = data.get("message") or data.get("reason") or str(data)[:300]
    try:      # a translation error carries its details as a JSON list in the message
        details = json.loads(message)
        if isinstance(details, list):
            message = "; ".join(f"{d.get('language', '')}: {d.get('message', '')}" for d in details)
    except (TypeError, ValueError):
        pass
    return f"{message} ({response.status_code})"


def _missing_languages(error_text):
    return [lang for lang in ("th", "en", "zh", "ms", "id", "vi")
            if f"{lang}: " in error_text and lang not in GRAB_LANGUAGES]


def _translation(english, chinese, extra=()):
    texts = {"en": english, "zh": chinese or english}
    texts.update({lang: english for lang in extra})
    return {"translation": texts, "originalTranslationFromDS": texts}


def _modifier_groups(product):
    groups = []
    for category in (AddOnCategory.objects.filter(branch=product.branch, products=product, active=True)
                     .prefetch_related("add_ons").order_by("order", "name")):
        add_ons = sorted((a for a in category.add_ons.all() if a.active), key=lambda a: (a.order, a.name))
        if not add_ons:
            continue
        maximum = category.max_select or len(add_ons)      # 0 means no limit
        groups.append({"name": category.name, "min": category.min_select,
                       "max": max(maximum, category.min_select, 1),
                       "modifiers": [(a.name, a.price) for a in add_ons]})
    return groups


def push_grab(product, client=None):
    """Create ``product`` at its branch's Grab outlet.  Returns
    ``({"item": id}, notes)``."""
    branch = product.branch
    if branch is None or not branch.grab_merchant_id:
        raise PushError("The branch is no longer linked to a Grab outlet.")
    grab = client or GrabPortal(branch.grab_merchant_id)
    groups = _modifier_groups(product)
    english = [product.name] + [g["name"] for g in groups] + [m for g in groups for m, _ in g["modifiers"]]
    chinese = translate(english)
    notes = []
    if chinese is None:
        chinese = english
        notes.append("Chinese name sent in English (no translation).")
    zh = dict(zip(english, chinese))

    menu = grab.call("GET", "/v2/menu", "the menu")
    try:
        category_id = menu["categories"][0]["categoryID"]
        selling_time_id = menu["sellingTimes"][0]["sellingTimeID"]
    except (KeyError, IndexError, TypeError):
        raise PushError("The outlet's Grab menu has no category or selling time to put the item in.")

    group_ids = []
    for group in groups:
        body = {"modifierGroup": {
            "modifierGroupID": "", "modifierGroupName": group["name"],
            "selectionRangeMin": group["min"], "selectionRangeMax": group["max"],
            "nameTranslation": _translation(group["name"], zh.get(group["name"])),
            "modifiers": [{"modifierID": "", "modifierName": name, "advancedPricing": {},
                           "priceInMin": int(round(Decimal(price) * 100)),
                           "nameTranslation": _translation(name, zh.get(name))}
                          for name, price in group["modifiers"]],
        }}
        made = grab.call("POST", "/v2/modifier-groups", f"the add-on group “{group['name']}”", body)
        group_id = made.get("modifierGroupID")
        if not group_id:
            raise PushError(f"Grab gave no id for the add-on group “{group['name']}”.")
        grab.call("POST", f"/v2/modifier-groups/{group_id}/proof", "the add-on group proof", {"proofImageURL": ""})
        group_ids.append(group_id)

    image_urls = []
    if product.image_url or product.image_base64:
        uploaded = grab.call("POST", "/v2/upload-file", "the photo", {
            "category": "menu_item_img", "menuGroupID": "",
            "file": {"data": base64.b64encode(prepare_image(product)).decode(), "type": "jpeg"}})
        if not uploaded.get("url"):
            raise PushError("Grab took the photo but gave no address for it.")
        image_urls.append(uploaded["url"])

    def item_body(extra_languages=()):
        return {"categoryID": category_id, "itemAttributeValues": [], "item": {
            "categoryID": category_id, "itemName": product.name,
            "priceInMin": int(round(Decimal(product.price) * 100)),
            "advancedPricing": {}, "purchasability": {}, "imageURL": "", "imageURLs": image_urls,
            "weight": None, "sellingTimeID": selling_time_id,
            "nameTranslation": _translation(product.name, zh.get(product.name), extra_languages)}}

    try:
        made = grab.call("POST", "/v2/upsert-item", "the item", item_body())
    except PushError as exc:
        extra = _missing_languages(str(exc))
        if not extra:
            raise
        made = grab.call("POST", "/v2/upsert-item", "the item", item_body(extra))
        notes.append(f"Grab also asked for {', '.join(extra)}; the English name was sent.")
    item_id = made.get("itemID")
    if not item_id:
        raise PushError("Grab created nothing: it gave no item id.")

    for group_id in group_ids:
        grab.call("POST", "/v2/item-modifier-groups", "attaching an add-on group",
                  {"itemID": item_id, "modifierGroupID": group_id, "menuGroupID": ""})
    if group_ids:
        grab.call("PUT", "/v1/menu-entities/sort-order", "ordering the add-on groups", {
            "menuGroupID": "", "parentEntityID": item_id, "parentEntityType": 5, "sortToEntityType": 6,
            "sorts": [{"resourceID": g, "sortOrder": i} for i, g in enumerate(group_ids)]})
    notes.append("Put in the first menu category; move it in the Grab portal if needed.")
    return {"item": item_id}, notes


# ── TikTok Shop ──────────────────────────────────────────────────────────────
class TikTokShop:
    """TikTok Shop Partner API (version 202309), signed as TikTok requires.
    The access token lives in this process's cache and is refreshed from
    ``TIKTOKSHOP_REFRESH_TOKEN``, exactly as instamator and shopify_django_app
    each do with the same credentials."""

    def __init__(self, http=None):
        self.app_key = settings.TIKTOKSHOP_APP_KEY
        self.app_secret = settings.TIKTOKSHOP_APP_SECRET
        self.shop_id = settings.TIKTOKSHOP_SHOP_ID
        self.shop_cipher = settings.TIKTOKSHOP_SHOP_CIPHER
        self.refresh_token = settings.TIKTOKSHOP_REFRESH_TOKEN
        if not (self.app_key and self.app_secret and self.shop_cipher and self.refresh_token):
            raise PushError("TikTok Shop is not set up here (TIKTOKSHOP_* settings).")
        self.http = http or httpx.Client(timeout=TIMEOUT)

    def sign(self, path, params, body_text=""):
        text = self.app_secret + path
        for key in sorted(params):
            if key not in ("sign", "access_token"):
                text += f"{key}{params[key]}"
        text += body_text + self.app_secret
        return hmac.new(self.app_secret.encode(), text.encode(), hashlib.sha256).hexdigest()

    def access_token(self, fresh=False):
        token = None if fresh else cache.get(TIKTOK_TOKEN_CACHE_KEY)
        if token:
            return token
        try:
            response = self.http.get(TIKTOK_AUTH, params={
                "app_key": self.app_key, "app_secret": self.app_secret,
                "refresh_token": self.refresh_token, "grant_type": "refresh_token"})
            data = response.json().get("data") or {}
        except (httpx.HTTPError, ValueError) as exc:
            raise PushError(f"Could not sign in to TikTok Shop: {exc}")
        token = data.get("access_token")
        if not token:
            raise PushError("TikTok Shop refused the sign-in (refresh token).")
        expires = int(data.get("access_token_expire_in") or 0) - int(time.time())
        cache.set(TIKTOK_TOKEN_CACHE_KEY, token, max(expires - 60, 60))
        return token

    def call(self, method, path, what, body=None, files=None, _retried=False):
        params = {"app_key": self.app_key, "timestamp": str(int(time.time())), "shop_id": self.shop_id}
        if not files:
            params["shop_cipher"] = self.shop_cipher
        body_text = json.dumps(body) if body is not None else ""
        params["sign"] = self.sign(path, params, body_text)
        headers = {"x-tts-access-token": self.access_token()}
        try:
            if files:
                response = self.http.request(method, TIKTOK_API + path, params=params, headers=headers, files=files)
            else:
                headers["content-type"] = "application/json"
                response = self.http.request(method, TIKTOK_API + path, params=params, headers=headers,
                                             content=body_text or None)
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise PushError(f"Could not reach TikTok Shop ({what}): {exc}")
        code = data.get("code")
        if code == 0:
            return data.get("data") or {}
        if code == TIKTOK_TOKEN_EXPIRED and not _retried:
            self.access_token(fresh=True)
            return self.call(method, path, what, body, files, _retried=True)
        raise PushError(f"TikTok Shop refused {what}: {data.get('message') or 'no reason given'} "
                        f"(code {code}).")


def _tiktok_title(name):
    title = name
    while len(title) < TIKTOK_TITLE_MIN:      # TikTok's minimum, padded as instamator did
        title += " " + name
    return title[:255]


def push_tiktok(product, client=None):
    """Create ``product`` as a TikTok Shop draft.  Returns
    ``({"item": product id, "sku": sku id}, notes)``."""
    tiktok = client or TikTokShop()
    if not (product.image_url or product.image_base64):
        raise PushError("TikTok needs a photo; add one first.")
    uploaded = tiktok.call("POST", f"/product/{TIKTOK_VERSION}/images/upload", "the photo",
                           files={"data": ("photo.jpg", prepare_image(product), "image/jpeg")})
    if not uploaded.get("uri"):
        raise PushError("TikTok took the photo but gave no reference for it.")
    made = tiktok.call("POST", f"/product/{TIKTOK_VERSION}/products", "the product", {
        "save_mode": "AS_DRAFT",
        "title": _tiktok_title(product.name),
        "description": f"<p>{product.name}</p>",
        "category_version": "v2",
        "category_id": TIKTOK_CATEGORY_ID,
        "main_images": [{"uri": uploaded["uri"]}],
        "package_weight": {"value": "1", "unit": "KILOGRAM"},
        "external_product_id": str(product.id),
        "skus": [{
            "inventory": [{"warehouse_id": TIKTOK_WAREHOUSE_ID}],
            "price": {"amount": str(Decimal(product.price).quantize(Decimal("0.01"))), "currency": "THB"},
            "seller_sku": product.name[:50],
            "external_sku_id": str(product.id),
        }],
    })
    skus = made.get("skus") or []
    if not made.get("product_id") and not made.get("id"):
        raise PushError("TikTok created nothing: it gave no product id.")
    return ({"item": str(made.get("product_id") or made.get("id")),
             "sku": str(skus[0].get("id", "")) if skus else ""},
            ["Created as a draft: check it and publish it in TikTok Seller Center."])
