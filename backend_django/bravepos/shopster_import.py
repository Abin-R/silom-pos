"""Go-live: bring what BravePOS needs over from Shopster (instamator, store 132).

Run with ``manage.py shopster_cutover`` (dry run unless ``--apply``).  Reads
instamator's tables on the shared Postgres; writes only BravePOS rows.  Every
step can be run again: what is already there is skipped.

* **drivers** — Shopster's active in-house drivers and carriers (Inter
  Express, Lalamove Bulk, the riders) become BravePOS drivers by name.
* **tiktok** — every product and variant Shopster linked to a TikTok SKU gets
  a ``ChannelListing`` on the CS branch's product, so the TikTok importer
  finds it (decided 2026-12-04).  A product only Shopster had (TikTok promo
  deals) is created as it is — name, price, category, photo, its Shopster id
  as Shopster ID — on sale at the CS branch and under Removed at every other
  branch, the way every new product is made.  A variant becomes its product
  plus the variant's options as add-ons.  Where Shopster gave one SKU to a
  product and to a variant (its leftover test variants), the product wins.
* **orders** — paid orders not yet delivered become CS orders, **placed but
  without a BravePOS sale** (decided 2026-12-04): Shopster already receipted
  them at PEAK and gave CRM points, so a sale here would bill them twice.  They
  are edited like any order; the first change to the bill, or a cancel, voids
  Shopster's PEAK receipt and CRM order and bills it here instead
  (``cs_orders.take_over``).  A slip Shopster already printed is not printed again.
  A TikTok order keeps its TikTok number, so the TikTok importer does not make
  it a second time.

The 60 product sale windows need no step: BravePOS already has them, with
the same dates, at every branch (checked 2026-12-04).
"""
from __future__ import annotations

import ast
import json
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from . import catalog, cs_orders, customers
from .models import AddOn, AddOnCategory, Branch, Category, ChannelListing, CsOrder, CsSlip, Driver, Product, Staff

STORE_ID = 132
OPEN_STATUSES = ("p", "a", "sp", "fp", "cv")      # placed, approved, preparing, prepared, verified
SOURCES = {1600: "line", 1601: "facebook", 1602: "instagram", 1603: "tiktok_shop", 1604: "shop",
           1605: "corporate", 1824: "marketing", 1935: "tiktok_shop", 2008: "hr", 2009: "compensation"}
TAGS = {2: "free", 3: "corporate", 4: "marketing", 5: "hr", 6: "staff_only",
        8: "advance_corporate", 9: "no_receipt_corporate"}           # VIP (1) and Owner (7) have no CS tag
PAYMENTS = {"b": "beam_qr", "bc": "beam_card", "t": "transfer", "c": "cash"}
ZERO = Decimal("0")


def _money(value):
    try:
        return Decimal(str(value if value not in (None, "") else 0)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return ZERO


# ── Reading Shopster ─────────────────────────────────────────────────────────
def _rows(sql, params=()):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        columns = [c[0] for c in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]


def read_drivers():
    return _rows("SELECT name, phone FROM instamator_app_inhousedriver "
                 "WHERE store_id = %s AND NOT deleted ORDER BY id", [STORE_ID])


def read_products(ids):
    """``{shopster id: product}`` with name, Thai name, price, category, photo."""
    if not ids:
        return {}
    rows = _rows("""SELECT p.id, p.name_en AS name, p.name_th, p.price, p.images, c.name_en AS category
                    FROM instamator_app_product p LEFT JOIN instamator_app_category c ON c.id = p.category_id
                    WHERE p.id = ANY(%s)""", [list(ids)])
    return {r["id"]: r for r in rows}


def read_tiktok_skus():
    """Shopster's TikTok SKUs: ``[{sku, product_id, options, kind}]``."""
    products = _rows("""SELECT id AS product_id, tiktok_shop_id AS sku FROM instamator_app_product
                        WHERE store_id = %s AND NOT deleted AND COALESCE(tiktok_shop_id, '') <> ''""", [STORE_ID])
    variants = _rows("""SELECT pv.product_id, pv.tiktok_shop_id AS sku,
                               ARRAY_REMOVE(ARRAY_AGG(vo.name_en ORDER BY vo.id), NULL) AS options
                        FROM instamator_app_productvariant pv
                        JOIN instamator_app_product p ON p.id = pv.product_id
                        LEFT JOIN instamator_app_productvariant_variants pvv ON pvv.productvariant_id = pv.id
                        LEFT JOIN instamator_app_variantoption vo ON vo.id = pvv.variantoption_id
                        WHERE p.store_id = %s AND NOT pv.deleted AND COALESCE(pv.tiktok_shop_id, '') <> ''
                        GROUP BY pv.id, pv.product_id, pv.tiktok_shop_id""", [STORE_ID])
    return ([dict(r, options=[], kind="product") for r in products]
            + [dict(r, options=list(r["options"] or []), kind="variant") for r in variants])


def read_open_orders(since):
    return _rows(f"""
        SELECT o.id, o.status, o.name, o.billing_phone, o.shipping_name, o.shipping_phone, o.address,
               o.address_info, o.address_coord, o.delivery_datetime, o.is_delivery, o.transport,
               o.payment_method, o.order_source_id, o.order_source_name, o.order_source_url, o.note,
               o.note_internal, o.shipping_price, o.total_price, o.additional_charges,
               o.additional_charges_reason, o.printed, o.tiktok_shop_order_number, o.created_at,
               o.transaction_datetime, o.cart_chat, o.peak_response, o.reggu_response,
               o.shipping_distance, o.shipping_duration,
               d.name AS driver, l.name AS location,
               sl.full_name AS agent, o.staff_username,
               ARRAY(SELECT ordertag_id FROM instamator_app_order_tags t WHERE t.order_id = o.id) AS tag_ids
        FROM instamator_app_order o
        LEFT JOIN instamator_app_inhousedriver d ON d.id = o.inhouse_driver_id
        LEFT JOIN instamator_app_location l ON l.id = o.location_id
        LEFT JOIN instamator_app_stafflogin sl ON sl.id = o.staff_login_id
        WHERE o.store_id = %s AND o.status IN ({", ".join(["%s"] * len(OPEN_STATUSES))})
          AND o.delivery_datetime >= %s
        ORDER BY o.delivery_datetime""", [STORE_ID, *OPEN_STATUSES, since])


def read_option_names(ids):
    if not ids:
        return {}
    return {r["id"]: r["name_en"] for r in _rows(
        "SELECT id, name_en FROM instamator_app_variantoption WHERE id = ANY(%s)", [list(ids)])}


def read_extra_option_labels(ids):
    """Shopster's extra options (``extraVariantOptions``: a two-tier cake's
    "Flavor 2") as its slip printed them: "Flavor 2: Strawberry Kiss"."""
    if not ids:
        return {}
    return {r["id"]: f"{r['variant']}: {r['option']}" for r in _rows(
        """SELECT o.id, o.name_en AS option, v.name AS variant FROM instamator_app_variantoption o
           JOIN instamator_app_variant v ON v.id = o.variant_id WHERE o.id = ANY(%s)""", [list(ids)])}


def read_bundle_names(ids):
    if not ids:
        return {}
    return {r["id"]: r["name_en"] for r in _rows(
        "SELECT id, name_en FROM instamator_app_bundle WHERE id = ANY(%s)", [list(ids)])}


# ── Drivers ──────────────────────────────────────────────────────────────────
def import_drivers(rows):
    made, kept = [], []
    for row in rows:
        name = (row.get("name") or "").strip()
        if not name:
            continue
        if Driver.objects.filter(name__iexact=name).exists():
            kept.append(name)
            continue
        Driver.objects.create(name=name[:120], phone=(row.get("phone") or "").strip()[:32])
        made.append(name)
    return {"created": made, "already there": kept}


# ── TikTok products and SKUs ─────────────────────────────────────────────────
def _first_image(images):
    # Shopster stores this column as Python's repr of the list
    # ("[{'image': ...}]"), not JSON; accept either.
    if isinstance(images, str):
        try:
            images = json.loads(images)
        except ValueError:
            try:
                images = ast.literal_eval(images)
            except (ValueError, SyntaxError):
                return ""
    for image in images or []:
        if isinstance(image, dict) and image.get("image"):
            return image["image"]
    return ""


def cs_product(cs, shopster_id, shopster, report, price=None):
    """The CS branch's product for a Shopster product: by Shopster ID, then by
    name; created as it is when the CS branch has neither — on sale at the CS
    branch, under Removed at every other branch.  ``price`` overrides
    Shopster's product price (a product with variants: its cheapest one)."""
    found = (Product.objects.filter(branch=cs, barcode=str(shopster_id)).order_by("-active").first()
             or (shopster and Product.objects.filter(branch=cs, name__iexact=(shopster["name"] or "").strip()).first()))
    if found or not shopster:
        return found
    category = None
    if shopster.get("category"):
        category = (Category.objects.filter(branch=cs, name__iexact=shopster["category"]).first()
                    or Category.objects.create(branch=cs, name=shopster["category"][:100]))
    product = Product(branch=cs, name=(shopster["name"] or f"Shopster product {shopster_id}").strip()[:200],
                      name_th=(shopster.get("name_th") or "")[:200],
                      price=_money(shopster.get("price")) if price is None else price,
                      category=category, image_url=_first_image(shopster.get("images")), active=True)
    if not catalog.barcode_taken(cs, str(shopster_id)):
        product.barcode = str(shopster_id)
    product.save()
    # Every other branch, named explicitly: while the CS branch is still ticked
    # Test branch (the rehearsal), product_branches would keep it to the
    # other test branches and the shops would never get their Removed copy.
    catalog.fanout_new_product(product, on_sale=False, on_sale_at={str(cs.id)},
                               branches=Branch.objects.exclude(pk=cs.pk).order_by("name"))
    report["products created"].append(product.name)
    return product


def import_tiktok(skus, cs):
    report = {"products created": [], "listings created": [], "already linked": [], "problems": []}
    product_skus = {s["sku"] for s in skus if s["kind"] == "product"}
    shopster = read_products({s["product_id"] for s in skus})
    for sku in skus:
        if sku["kind"] == "variant" and sku["sku"] in product_skus:
            report["problems"].append(f"SKU {sku['sku']} is on a product and on a variant of Shopster product "
                                      f"{sku['product_id']}; the product's link was kept.")
            continue
        if ChannelListing.objects.filter(channel="tiktok", external_sku_id=sku["sku"]).exists():
            report["already linked"].append(sku["sku"])
            continue
        product = cs_product(cs, sku["product_id"], shopster.get(sku["product_id"]), report)
        if product is None:
            report["problems"].append(f"SKU {sku['sku']}: Shopster product {sku['product_id']} is missing.")
            continue
        ChannelListing.objects.create(channel="tiktok", product=product, external_sku_id=sku["sku"],
                                      add_ons=sku["options"], status="done", source="imported",
                                      notes="Created on TikTok by Shopster.")
        report["listings created"].append(f"{sku['sku']} → {product.name}"
                                          + (f" + {', '.join(sku['options'])}" if sku["options"] else ""))
    return report


# ── Products CS sells, with their variants as add-ons ────────────────────────
# Shopster variant types that are not choices: a free-text note and a file.
# BravePOS keeps those on the order (customer note, reference photos).
_NOT_CHOICES = {"n", "f"}


def read_sold_product_ids(since):
    """Shopster products of store 132 sold since ``since`` or in an order still
    to be delivered (owner, 2026-12-09)."""
    return [r["id"] for r in _rows(f"""
        SELECT DISTINCT ci.product_id AS id FROM instamator_app_cartitem ci
        JOIN instamator_app_order o ON o.id = ci.order_id
        WHERE o.store_id = %s AND ci.quantity > 0 AND ci.product_id IS NOT NULL
          AND o.status NOT IN ('c', 'd', 'o')
          AND (o.created_at >= %s OR (o.status IN ({", ".join(["%s"] * len(OPEN_STATUSES))})
                                      AND o.delivery_datetime >= now()))""",
        [STORE_ID, since, *OPEN_STATUSES])]


def read_variants(ids):
    """``{product id: {"groups": [...], "combos": [...]}}`` — each group with
    its options; each combo (Shopster's ProductVariant) with its price and the
    option ids it is made of."""
    if not ids:
        return {}
    groups = _rows("""SELECT id, product_id, name_en, name_th, type, is_mandatory, is_extra_field
                      FROM instamator_app_variant
                      WHERE product_id = ANY(%s) AND NOT deleted AND active
                      ORDER BY product_id, display_index, id""", [list(ids)])
    options = _rows("""SELECT id, variant_id, name_en, name_th, additional_price
                       FROM instamator_app_variantoption
                       WHERE variant_id = ANY(%s) AND NOT deleted AND active
                       ORDER BY display_index, id""", [[g["id"] for g in groups]]) if groups else []
    combos = _rows("""SELECT pv.product_id, pv.price, ARRAY_AGG(pvv.variantoption_id) AS option_ids
                      FROM instamator_app_productvariant pv
                      JOIN instamator_app_productvariant_variants pvv ON pvv.productvariant_id = pv.id
                      WHERE pv.product_id = ANY(%s) AND NOT pv.deleted AND pv.active
                      GROUP BY pv.id, pv.product_id, pv.price""", [list(ids)])
    out = {pid: {"groups": [], "combos": []} for pid in ids}
    by_group = {}
    for o in options:
        by_group.setdefault(o["variant_id"], []).append(o)
    for g in groups:
        out[g["product_id"]]["groups"].append(dict(g, options=by_group.get(g["id"], [])))
    for c in combos:
        out[c["product_id"]]["combos"].append(dict(c, option_ids=list(c["option_ids"] or [])))
    return out


def _grab_only(option):
    # "Size GRAB - 0.6LB": a size sold only on Grab.
    return "grab" in (option.get("name_en") or "").lower()


def plan_variants(variants):
    """How a Shopster product's variants become add-on groups.

    Returns ``(base, groups, problems)``.  ``base`` is the cheapest variant's
    price (the product's price), or None when it has no priced variants.  Each
    group: ``{"name", "name_th", "min", "max", "options": [(name, name_th,
    extra price)]}``.  A variant choice (Size, Flavour 1, Colour) is a required
    pick of one, each option priced at what it adds to the cheapest variant;
    an extra (Flavour 2, Add-ons) is optional at Shopster's own extra price.
    Notes and files are left to the order.  ``problems``: products whose
    prices are not a base plus one amount per option."""
    excluded = {o["id"] for g in variants["groups"] for o in g["options"] if _grab_only(o)}
    combos = [c for c in variants["combos"] if not excluded & set(c["option_ids"])]
    base = min((_money(c["price"]) for c in combos), default=None)
    delta = {}
    if combos:
        for c in combos:
            for oid in c["option_ids"]:
                price = _money(c["price"]) - base
                delta[oid] = min(delta.get(oid, price), price)
    groups, problems = [], []
    for g in variants["groups"]:
        if g["type"] in _NOT_CHOICES:
            continue
        options = [o for o in g["options"] if o["id"] not in excluded]
        if not options:
            continue
        if not g["is_extra_field"]:
            low, high = 1, 1
            priced = [(o, delta.get(o["id"], _money(o["additional_price"]))) for o in options]
        else:
            many = g["type"] in ("m", "q")
            low, high = (1 if g["is_mandatory"] and not many else 0), (0 if many else 1)
            priced = [(o, _money(o["additional_price"])) for o in options]
        groups.append({"name": (g["name_en"] or "Options").strip()[:120], "name_th": (g["name_th"] or "")[:120],
                       "min": low, "max": high,
                       "options": [((o["name_en"] or "").strip()[:200], (o["name_th"] or "")[:200], price)
                                   for o, price in priced]})
    for c in combos:
        if _money(c["price"]) != base + sum((delta[o] for o in c["option_ids"]), ZERO):
            problems.append(f"variant prices are not one amount per option (e.g. {_money(c['price'])}); "
                            f"check its add-on prices")
            break
    return base, groups, problems


def _add_on_groups(cs, product, groups):
    for order, g in enumerate(groups):
        category = AddOnCategory.objects.create(branch=cs, name=g["name"], name_th=g["name_th"],
                                                min_select=g["min"], max_select=g["max"], order=order)
        category.add_ons.add(*[AddOn.objects.create(branch=cs, name=name, name_th=name_th, price=price, order=i)
                               for i, (name, name_th, price) in enumerate(g["options"])])
        category.products.add(product)


def import_products(ids, cs):
    """Bring the Shopster products CS sells over to the CS branch: a missing
    one is created on sale there and under Removed at every other branch
    (`cs_product`); its variants, and those of one already there that has
    no add-ons yet, become add-on groups on the CS branch (`plan_variants`).
    Safe to run again: a product already there with add-ons is left alone."""
    report = {"products created": [], "already there": [], "add-ons added": [], "problems": []}
    shopster = read_products(ids)
    variants = read_variants(ids)
    for pid in sorted(ids):
        row = shopster.get(pid)
        if row is None:
            report["problems"].append(f"Shopster product {pid} is missing.")
            continue
        base, groups, problems = plan_variants(variants.get(pid, {"groups": [], "combos": []}))
        before = len(report["products created"])
        product = cs_product(cs, pid, row, report, price=base)
        if len(report["products created"]) == before:
            report["already there"].append(product.name)
        if not groups:
            continue
        if product.addon_categories.filter(branch=cs).exists():
            continue
        _add_on_groups(cs, product, groups)
        report["add-ons added"].append(
            f"{product.name} (฿{product.price}): "
            + "; ".join(f"{g['name']} [{'pick 1' if g['min'] else 'optional'}] "
                        + ", ".join(f"{n}" + (f" +{p}" if p else "") for n, _, p in g["options"])
                        for g in groups))
        if base is not None and product.price != base:
            problems.append(f"its BravePOS price {product.price} differs from Shopster's cheapest variant {base}")
        report["problems"] += [f"{product.name}: {p}" for p in problems]
    return report


# ── Open orders ──────────────────────────────────────────────────────────────
def _coords(text):
    try:
        point = json.loads(text) if text else None
        return Decimal(str(point["lat"])).quantize(Decimal("0.000001")), \
            Decimal(str(point["lng"])).quantize(Decimal("0.000001"))
    except (ValueError, KeyError, TypeError, InvalidOperation):
        return None, None


def _billing(row):
    """What Shopster billed the order with, for ``cs_orders.take_over``."""
    def as_dict(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return {}
        return value if isinstance(value, dict) else {}
    peak, reggu = as_dict(row.get("peak_response")), as_dict(row.get("reggu_response"))
    billing = {}
    receipt = peak.get("receipt") if isinstance(peak.get("receipt"), dict) else {}
    if receipt.get("code"):
        billing["peak_receipt_code"] = receipt["code"]
    elif peak and not set(row.get("tag_ids") or []) & {8, 9}:
        # Something was sent to PEAK but no receipt was recorded: voiding
        # cannot be done safely from here.
        billing["unknown"] = True
    # Only the CRM's own orders (marked "crm"), not Reggu's from before it.
    if reggu.get("order_id") and reggu.get("system") == "crm":
        billing["crm_order_id"] = reggu["order_id"]
    return billing


def _chat_link(url):
    url = (url or "").strip()
    return "" if not url or "shopster.ai" in url else url[:500]


def _cart_items(cart):
    if isinstance(cart, str):
        try:
            cart = json.loads(cart)
        except ValueError:
            cart = []
    first = cart[0] if isinstance(cart, list) and cart else {}
    # A line taken off in Shopster stays in its cart with quantity 0 (its
    # slip printed only quantity > 0): it is not part of the order (owner,
    # 2026-12-15 — 21 imported orders had them back as quantity 1).
    return [it for it in (first or {}).get("items") or [] if _quantity(it) > 0]


def _quantity(item):
    try:
        return int(item.get("quantity") or 0)
    except (TypeError, ValueError):
        return 0


def _lines(cs, items, names, options, bundles, extras=None):
    lines = []
    for item in items:
        try:
            shopster_id = int(str(item.get("id") or "").lstrip("b"))
        except ValueError:
            shopster_id = None
        variant = item.get("productVariant") or {}
        if item.get("itemType") == "bundle":
            name = bundles.get(shopster_id) or f"Shopster bundle {shopster_id}"
            product = Product.objects.filter(branch=cs, name__iexact=name).first()
        else:
            shopster = names.get(shopster_id)
            name = (shopster or {}).get("name") or item.get("name") or f"Shopster product {shopster_id}"
            product = cs_product(cs, shopster_id, None, None) if shopster_id else None
            product = product or Product.objects.filter(branch=cs, name__iexact=name).first()
        unit = item.get("price") if item.get("price") is not None else variant.get("price")
        lines.append({
            "product_id": str(product.id) if product else None,
            "name": product.name if product else name,
            "price": str(_money(unit)), "qty": _quantity(item),
            "add_ons": [{"add_on_id": None, "name": options[o], "price": "0.00", "qty": 1}
                        for o in variant.get("variants") or [] if o in options]
                       + [{"add_on_id": None, "name": (extras or {})[o], "price": "0.00", "qty": 1}
                          for o in item.get("extraVariantOptions") or [] if o in (extras or {})],
        })
    return lines


def _customisations(items, lines):
    """Shopster's per-item "Customizations desc" (the words on the cake), as
    lines for the order's customer note — BravePOS keeps customisations on
    the order, not per item (owner, 2026-12-08): "Forest Fairy Cake: Happy
    birthday Nok"."""
    out = []
    for item, line in zip(items, lines):
        text = "; ".join(str(n.get("value") or "").strip() for n in item.get("notes") or []
                         if isinstance(n, dict) and str(n.get("value") or "").strip())
        if text:
            out.append(f"{line['name']}: {text}")
    return out


def _reference_files(items):
    """The "Reference File" links on a Shopster cart (photos it keeps on its
    CDN): they come over as the order's reference photos, by link."""
    return [str(f.get("value")).strip() for it in items for f in it.get("files") or []
            if isinstance(f, dict) and str(f.get("value") or "").startswith(("https://", "http://"))]


def import_open_orders(rows, cs):
    report = {"created": [], "already there": [], "problems": []}
    all_items = {r["id"]: _cart_items(r["cart_chat"]) for r in rows}
    product_ids, option_ids, bundle_ids, extra_ids = set(), set(), set(), set()
    for items in all_items.values():
        for item in items:
            raw = str(item.get("id") or "")
            if item.get("itemType") == "bundle" and raw.lstrip("b").isdigit():
                bundle_ids.add(int(raw.lstrip("b")))
            elif raw.isdigit():
                product_ids.add(int(raw))
            option_ids.update((item.get("productVariant") or {}).get("variants") or [])
            extra_ids.update(item.get("extraVariantOptions") or [])
    names, options, bundles = read_products(product_ids), read_option_names(option_ids), read_bundle_names(bundle_ids)
    extras = read_extra_option_labels(extra_ids)
    pickup_default = cs_orders.default_pickup_branch()

    for row in rows:
        if CsOrder.objects.filter(shopster_order_id=row["id"]).exists():
            report["already there"].append(row["id"])
            continue
        tiktok_no = (row.get("tiktok_shop_order_number") or "").strip()
        if tiktok_no and CsOrder.objects.filter(channel_order_id=tiktok_no).exists():
            report["already there"].append(row["id"])
            continue
        try:
            lines = _lines(cs, all_items[row["id"]], names, options, bundles, extras)
            cs_order = _open_order(cs, row, lines, pickup_default,
                                   _customisations(all_items[row["id"]], lines))
            CsSlip.objects.bulk_create([CsSlip(cs_order=cs_order, kind="reference", url=url[:500],
                                               uploaded_by_name="Shopster")
                                        for url in _reference_files(all_items[row["id"]])])
        except Exception as exc:          # noqa: BLE001 — report the order, carry on with the rest
            report["problems"].append(f"Shopster #{row['id']}: {exc}")
            continue
        report["created"].append(f"#{row['id']} → {cs_order.reference}")
    return report


def _open_order(cs, row, lines, pickup_default, customisations=()):
    lat, lng = _coords(row.get("address_coord"))
    gross = sum((Decimal(l["price"]) * l["qty"] for l in lines), ZERO)
    fee, charge, total = _money(row.get("shipping_price")), _money(row.get("additional_charges")), _money(row.get("total_price"))
    discount = gross + fee + charge - total
    agent = (row.get("agent") or "").strip()
    staff = Staff.objects.filter(chatwoot_email__iexact=agent).first() if agent else None
    location = (row.get("location") or "").strip()
    pickup = Branch.objects.filter(name__iexact=location).first() if location else None
    source = SOURCES.get(row.get("order_source_id"), "")
    internal = (row.get("note_internal") or "").strip()
    cs_order = CsOrder(
        branch=cs, status="placed", shopster_order_id=row["id"], shopster_billing=_billing(row),
        channel_order_id=(row.get("tiktok_shop_order_number") or "").strip(),
        customer_name=(row.get("name") or "").strip()[:200],
        phone=customers.to_e164(row.get("billing_phone") or "") or "",
        source=source, source_name=(row.get("order_source_name") or "").strip()[:200],
        # A link to the chat it came from; Shopster's own take-order page
        # links die with Shopster.
        chat_url=_chat_link(row.get("order_source_url")),
        tags=[TAGS[t] for t in row.get("tag_ids") or [] if t in TAGS],
        items=lines, is_delivery=bool(row.get("is_delivery")),
        pickup_branch=pickup or pickup_default, delivery_at=row.get("delivery_datetime"),
        address=(row.get("address") or "").strip(), address_info=(row.get("address_info") or "").strip()[:300],
        lat=lat, lng=lng,
        recipient_name=(row.get("shipping_name") or "").strip()[:200],
        recipient_phone=customers.to_e164(row.get("shipping_phone") or "") or "",
        vehicle="car" if row.get("transport") == "car" else "bike",
        # Shopster measured these when the order was taken (bravepos.distance).
        shipping_distance=row.get("shipping_distance") if row.get("is_delivery") else None,
        shipping_duration=row.get("shipping_duration") if row.get("is_delivery") else None,
        delivery_fee=fee,
        driver=Driver.objects.filter(name__iexact=(row.get("driver") or "").strip()).first() if row.get("driver") else None,
        extra_charge=charge + max(-discount, ZERO),
        extra_charge_reason=(row.get("additional_charges_reason") or "")[:150],
        extra_discount=max(discount, ZERO), extra_discount_reason="Shopster discounts" if discount > 0 else "",
        goods_total=total, total=total, paid_amount=total,
        payment_method=PAYMENTS.get(row.get("payment_method"), "transfer"),
        customer_note="\n".join(x for x in [(row.get("note") or "").strip()] + list(customisations) if x),
        internal_note=(internal + "\n" if internal else "") + f"Imported from Shopster order #{row['id']}.",
        # Shopster's print device already printed it: no second slip.
        printed_at=timezone.now() if row.get("printed") else None,
        created_by=staff, created_by_name=(row.get("staff_username") or agent or "Shopster")[:120],
        updated_by_name="Shopster import",
        placed_at=row.get("transaction_datetime") or row.get("created_at") or timezone.now(),
    )
    cs_orders._link_customer(cs_order)
    for _ in range(cs_orders.REFERENCE_RETRIES):
        cs_order.reference = cs_orders._next_reference()
        try:
            with transaction.atomic():
                cs_order.save()
            return cs_order
        except IntegrityError:
            continue
    raise RuntimeError("could not number the order")
