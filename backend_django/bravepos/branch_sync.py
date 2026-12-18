"""Making other branches match one branch — the backoffice Sync branches page.

Everything a branch owns is a set of per-branch rows: its products, its
categories, its promotions, its stock-in and stock-out types, its add-ons.  Opening a new shop, or
adding something at one shop that the others should have, is the same job for
each of them — "make that branch's list look like this one".  This module
holds one *section* per list, in the order they must run, and the page drives
whichever sections the admin ticks.

Every section follows the rule products always have:

* **add** what the target is missing, **edit** what it has to match;
* rows only the target has are **left alone** — a branch may run things of
  its own.  The exception is payment types, which mirror: the target's
  Custom Pay list becomes the source's exactly, extras deleted;
* the preview names every row it would touch, and writes nothing.

Adding a list is one more `Section` in
`SECTIONS`: a ``preview`` and an ``apply`` that each take
``(source, target, ctx)``.

``ctx`` is built once per run by `context`: the source's rows are read once,
not once per target, and a section can see which other sections are running
(the promotions preview needs to know products are travelling too).
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Callable

from . import add_ons, catalog, discounts
from .models import (
    RESERVED_STOCK_TYPE_MESSAGE, DiscountType, PaymentType, StockInReason, StockOutReason,
    is_reserved_stock_type,
)


@dataclass(frozen=True)
class Section:
    key: str
    label: str
    blurb: str
    preview: Callable
    apply: Callable


def _norm(name):
    return (name or "").strip().lower()


# ── Categories ──────────────────────────────────────────────────────────────
def _source_parents(cats):
    seen, out = set(), []
    for c in cats:
        p = c.parent_category
        if p is not None and p.id not in seen:
            seen.add(p.id)
            out.append(p)
    return out


def preview_categories(source, target, ctx):
    cats, _ = ctx["catalogue"]
    adding, updating = [], []
    for cat in cats:
        dest = catalog._find(target.categories, cat.name)
        if dest is None:
            adding.append(cat.name)
            continue
        changed = catalog._diff(dest, cat, catalog.CATEGORY_FIELDS)
        want = cat.parent_category.name if cat.parent_category_id else ""
        have = dest.parent_category.name if dest.parent_category_id else ""
        if want and _norm(want) != _norm(have):
            changed.append("group")
        if changed:
            updating.append({"name": cat.name, "changes": [
                {"name_th": "Thai name", "parent_category": "group"}.get(f, f)
                for f in changed]})
    have_parents = {_norm(n) for n in target.parent_categories.values_list("name", flat=True)}
    return {
        "adding": adding,
        "updating": updating,
        "parents_adding": sorted(p.name for p in _source_parents(cats)
                                 if _norm(p.name) not in have_parents),
        "already": len(cats) - len(adding) - len(updating),
    }


def apply_categories(source, target, ctx):
    cats, _ = ctx["catalogue"]
    parent_map = {}
    for p in _source_parents(cats):
        parent_map[p.id], _, _ = catalog.upsert_parent(target, p, update_existing=True)
    out = {"created": 0, "updated": 0}
    for cat in cats:
        dest, action, _ = catalog.upsert_category(target, cat, update_existing=True)
        moved = catalog._file_under(dest, parent_map.get(cat.parent_category_id),
                                    overwrite=True)
        if action == "created":
            out["created"] += 1
        elif action == "updated" or moved:
            out["updated"] += 1
    return out


# ── Products ────────────────────────────────────────────────────────────────
def preview_products(source, target, ctx):
    return catalog.preview(source, target, ctx["catalogue"], removed=ctx["removed"],
                           restore=ctx["retire"])


def apply_products(source, target, ctx):
    return catalog.copy_catalogue(
        source, target, catalogue=ctx["catalogue"],
        removed=ctx["removed"], retire=ctx["retire"], mirror=True,
    )


# ── Stock-out types ─────────────────────────────────────────────────────────
STOCK_OUT_FIELDS = ("name_th", "active", "is_waste")


def add_stock_out_type(branch, name, name_th, active=True, is_waste=False):
    """A new stock-out type at ``branch``, last in its list."""
    if is_reserved_stock_type(name):
        raise ValueError(RESERVED_STOCK_TYPE_MESSAGE)
    last = StockOutReason.objects.filter(branch=branch).order_by("-sort_order").first()
    return StockOutReason.objects.create(
        branch=branch, name=name, name_th=name_th, active=active, is_waste=is_waste,
        sort_order=(last.sort_order + 1) if last else 0,
    )


def _stock_out_plan(target, ctx):
    have = {_norm(r.name): r for r in StockOutReason.objects.filter(branch=target)}
    plan = []
    for r in ctx["stock_out"]:
        dest = have.get(_norm(r.name))
        if dest is None:
            # A type the source has hidden is not offered there either, so a
            # branch that never had it gains nothing by getting it hidden.
            if r.active:
                plan.append(("create", r, None, []))
            continue
        changed = [f for f in STOCK_OUT_FIELDS if getattr(dest, f) != getattr(r, f)]
        plan.append(("update" if changed else "same", r, dest, changed))
    return plan


def preview_stock_out(source, target, ctx):
    plan = _stock_out_plan(target, ctx)
    return {
        "adding": [r.name for a, r, _, _ in plan if a == "create"],
        "updating": [{"name": r.name, "changes": [
            {"name_th": "Thai name", "active": "shown/hidden", "is_waste": "waste"}[f]
            for f in ch]}
            for a, r, _, ch in plan if a == "update"],
        "already": sum(1 for a, *_ in plan if a == "same"),
    }


def apply_stock_out(source, target, ctx):
    out = {"created": 0, "updated": 0}
    for action, r, dest, changed in _stock_out_plan(target, ctx):
        if action == "create":
            add_stock_out_type(target, r.name, r.name_th, r.active, r.is_waste)
            out["created"] += 1
        elif action == "update":
            for f in changed:
                setattr(dest, f, getattr(r, f))
            dest.save(update_fields=changed)
            out["updated"] += 1
    return out


# ── Stock-in types ─────────────────────────────────────────────────────────
STOCK_IN_FIELDS = ("name_th", "active")


def add_stock_in_type(branch, name, name_th, active=True):
    """A new stock-in type at ``branch``, last in its list."""
    if is_reserved_stock_type(name):
        raise ValueError(RESERVED_STOCK_TYPE_MESSAGE)
    last = StockInReason.objects.filter(branch=branch).order_by("-sort_order").first()
    return StockInReason.objects.create(
        branch=branch, name=name, name_th=name_th, active=active,
        sort_order=(last.sort_order + 1) if last else 0,
    )


def _stock_in_plan(target, ctx):
    target_rows = list(StockInReason.objects.filter(branch=target))
    have = {_norm(r.name): r for r in target_rows}
    source_counts = Counter(_norm(r.name) for r in ctx["stock_in"])
    target_counts = Counter(_norm(r.name) for r in target_rows)
    plan = []
    reported = set()
    for r in ctx["stock_in"]:
        key = _norm(r.name)
        if source_counts[key] > 1 or target_counts[key] > 1:
            if key not in reported:
                plan.append(("skip", r, None, [
                    f"{r.name} — duplicate type name in the source or target branch",
                ]))
                reported.add(key)
            continue
        dest = have.get(key)
        if dest is None:
            # A type the source has hidden is not offered there either, so a
            # branch that never had it gains nothing by getting it hidden.
            if r.active:
                plan.append(("create", r, None, []))
            continue
        changed = [f for f in STOCK_IN_FIELDS if getattr(dest, f) != getattr(r, f)]
        plan.append(("update" if changed else "same", r, dest, changed))
    return plan


def preview_stock_in(source, target, ctx):
    plan = _stock_in_plan(target, ctx)
    return {
        "adding": [r.name for a, r, _, _ in plan if a == "create"],
        "updating": [{"name": r.name, "changes": [
            {"name_th": "Thai name", "active": "shown/hidden"}[f] for f in ch]}
            for a, r, _, ch in plan if a == "update"],
        "already": sum(1 for a, *_ in plan if a == "same"),
        "skipped": [ch[0] for a, _, _, ch in plan if a == "skip"],
    }


def apply_stock_in(source, target, ctx):
    out = {"created": 0, "updated": 0, "skipped": []}
    for action, r, dest, changed in _stock_in_plan(target, ctx):
        if action == "create":
            add_stock_in_type(target, r.name, r.name_th, r.active)
            out["created"] += 1
        elif action == "update":
            for f in changed:
                setattr(dest, f, getattr(r, f))
            dest.save(update_fields=changed)
            out["updated"] += 1
        elif action == "skip":
            out["skipped"].extend(changed)
    return out


# ── Payment types (the till's Custom Pay list) ─────────────────────────────
# The one section that mirrors rather than merges: after a sync the target's
# list is the source's — same types, same spelling, same shown/hidden, same
# order — and a type only the target had is deleted.  Safe because a sale
# keeps the payment name as text (`PaymentType`), so deleting a type never
# touches a past sale or report.
def _payment_plan(target, ctx):
    """``(pairs, removing)``: each source row with the target row it becomes
    (``None`` = create), and the target rows nobody claimed.

    Exact name first, then ignoring case, so ``QR``/``qr`` at the target
    becomes the source's spelling instead of a second row beside it."""
    source_rows = ctx["payment_types"]
    left = list(PaymentType.objects.filter(branch=target))
    pairs = {}
    for match in (lambda a, b: a.name == b.name,
                  lambda a, b: _norm(a.name) == _norm(b.name)):
        for r in source_rows:
            if r.pk in pairs:
                continue
            dest = next((d for d in left if match(r, d)), None)
            if dest is not None:
                pairs[r.pk] = dest
                left.remove(dest)
    return [(r, pairs.get(r.pk)) for r in source_rows], left


def preview_payment_types(source, target, ctx):
    pairs, removing = _payment_plan(target, ctx)
    adding, updating, already = [], [], 0
    for r, dest in pairs:
        if dest is None:
            adding.append(r.name if r.active else f"{r.name} (hidden)")
            continue
        changes = []
        if dest.name != r.name:
            changes.append(f"spelling “{dest.name}” → “{r.name}”")
        if dest.active != r.active:
            changes.append("shown" if r.active else "hidden")
        if changes:
            updating.append({"name": r.name, "changes": changes})
        else:
            already += 1
    now = list(PaymentType.objects.filter(branch=target).values_list("name", flat=True))
    after = [r.name for r, _ in pairs]
    return {
        "adding": adding,
        "updating": updating,
        "removing": [d.name for d in removing],
        # The whole list as the till will show it, whenever that differs —
        # an order-only change has nothing else to show it by.
        "final_order": after if now != after else [],
        "already": already,
    }


def apply_payment_types(source, target, ctx):
    pairs, removing = _payment_plan(target, ctx)
    out = {"created": 0, "updated": 0, "removed": len(removing), "reordered": 0}
    # Deletes first, so a freed name can be taken in the same run.
    PaymentType.objects.filter(pk__in=[d.pk for d in removing]).delete()
    for position, (r, dest) in enumerate(pairs):
        if dest is None:
            PaymentType.objects.create(branch=target, name=r.name, active=r.active,
                                       sort_order=position)
            out["created"] += 1
            continue
        changed = [f for f in ("name", "active") if getattr(dest, f) != getattr(r, f)]
        if changed:
            out["updated"] += 1
        if dest.sort_order != position:
            changed.append("sort_order")
            out["reordered"] = 1
        for f in changed:
            setattr(dest, f, getattr(r, f) if f != "sort_order" else position)
        if changed:
            dest.save(update_fields=changed)
    return out


# ── Promotions ──────────────────────────────────────────────────────────────
def _promo_plan(target, dt, assume=()):
    """``(action, reason)`` for one promotion at ``target``.

    A copy is found by ``group_id`` only.  A promotion of the target's own
    that merely shares the name is the target's, and is not taken over: the
    sync skips and says so, rather than rewriting something nobody linked.
    """
    copy = DiscountType.objects.filter(group_id=dt.group_id, branch=target).first()
    if copy is None and DiscountType.objects.filter(
            branch=target, name__iexact=dt.name).exists():
        return "skip", f"{target.name} already has its own promotion called “{dt.name}”"
    reason = discounts.promotion_blocker(dt, target, assume=assume)
    if reason:
        return "skip", f"{target.name} {reason}"
    return ("create" if copy is None else "update"), None


def preview_promotions(source, target, ctx):
    # When products/categories travel in the same run, what they will add
    # counts as present — otherwise every promotion on a new branch would
    # preview as skipped and then go through.
    assume = set()
    if "products" in ctx["sections"] or "categories" in ctx["sections"]:
        cats, prods = ctx["catalogue"]
        assume |= {_norm(c.name) for c in cats}
        if "products" in ctx["sections"]:
            assume |= {_norm(p.name) for p in prods}
    adding, updating, skipped = [], [], []
    for dt in ctx["promotions"]:
        action, reason = _promo_plan(target, dt, assume)
        label = f"{dt.code} {dt.name}" if dt.code else dt.name
        if action == "create":
            adding.append(label)
        elif action == "update":
            updating.append({"name": label, "changes": ["edited to match"]})
        else:
            skipped.append(f"{label} — {reason}")
    return {"adding": adding, "updating": updating, "skipped": skipped, "already": 0}


def apply_promotions(source, target, ctx):
    out = {"created": 0, "updated": 0, "skipped": []}
    for dt in ctx["promotions"]:
        action, reason = _promo_plan(target, dt)
        if action == "skip":
            out["skipped"].append(f"{dt.name} ({reason})")
            continue
        result, reason = discounts.copy_promotion_to(dt, target)
        if result == "skipped":
            out["skipped"].append(f"{dt.name} ({reason})")
        else:
            out[result] += 1
    return out


def source_promotions(branch):
    """Running, scheduled and paused promotions — not ones that have ended."""
    rows = (DiscountType.objects.filter(branch=branch)
            .select_related("free_product", "free_category")
            .prefetch_related("products", "categories",
                              "conditions__product", "conditions__category"))
    return [d for d in rows if d.status != DiscountType.STATUS_ENDED]


# ── Add-ons and add-on categories ───────────────────────────────────────────
# The same rules as "Sync to all branches" on the add-on forms (add_ons.py):
# matched by name, each category linked to the target's own copies of its
# products (matched by name).  A row the source has switched off is not
# created where it does not exist yet, as with the stock types.
def _add_on_target_products(target, products, ctx):
    """``(found, coming, missing)`` for a category's products at ``target``:
    there now; not there yet but added by the products section of this same
    run (it runs first); and not sold there at all, so left unlinked."""
    found = add_ons._target_products(target, products)
    found_names = {_norm(p.name) for p in found}
    absent = [p for p in products if _norm(p.name) not in found_names]
    travelling = "products" in ctx["sections"]
    coming = [p for p in absent if travelling and p.active]
    missing = [p for p in absent if p not in coming]
    return found, coming, missing


def _missing_note(cat, target, missing):
    names = ", ".join(p.name for p in missing[:3]) + (
        f" +{len(missing) - 3} more" if len(missing) > 3 else "")
    return (f"{cat.name}: not linked to {names} — {target.name} does not sell "
            f"{'it' if len(missing) == 1 else 'them'}")


def preview_add_ons(source, target, ctx):
    if not add_ons.enabled_for(target):
        return {"adding": [], "updating": [], "already": 0,
                "skipped": [f"{target.name} does not have add-ons switched on"]}
    adding, updating, skipped, already = [], [], [], 0
    for a in ctx["add_ons"]:
        dest = catalog._find(target.add_ons, a.name)
        if dest is None:
            if a.active:
                adding.append(a.name)
            continue
        changed = catalog._diff(dest, a, add_ons.ADD_ON_FIELDS)
        if changed:
            updating.append({"name": a.name, "changes": [
                {"name_th": "Thai name", "active": "on/off"}.get(f, f) for f in changed]})
        else:
            already += 1
    for cat in ctx["add_on_categories"]:
        label = f"Category {cat.name}"
        products = list(cat.products.all())
        found, coming, missing = _add_on_target_products(target, products, ctx)
        dest = catalog._find(target.add_on_categories, cat.name)
        if dest is None:
            if not cat.active:
                continue
            adding.append(label)
        else:
            changed = [{"name_th": "Thai name", "min_select": "minimum picks",
                        "max_select": "maximum picks", "active": "on/off"}.get(f, f)
                       for f in catalog._diff(dest, cat, add_ons.CATEGORY_FIELDS)]
            if ({_norm(a.name) for a in cat.add_ons.all()}
                    != {_norm(n) for n in dest.add_ons.values_list("name", flat=True)}):
                changed.append("add-ons in it")
            have = set(dest.products.values_list("pk", flat=True))
            if coming or have != {p.pk for p in found}:
                changed.append("products linked")
            if changed:
                updating.append({"name": label, "changes": changed})
            else:
                already += 1
        if missing:
            skipped.append(_missing_note(cat, target, missing))
    return {"adding": adding, "updating": updating, "skipped": skipped, "already": already}


def apply_add_ons(source, target, ctx):
    out = {"created": 0, "updated": 0, "skipped": []}
    if not add_ons.enabled_for(target):
        out["skipped"].append(f"{target.name} does not have add-ons switched on")
        return out
    for a in ctx["add_ons"]:
        if not a.active and catalog._find(target.add_ons, a.name) is None:
            continue
        _, created, changed = add_ons._upsert_add_on(target, a)
        if created:
            out["created"] += 1
        elif changed:
            out["updated"] += 1
    for cat in ctx["add_on_categories"]:
        if not cat.active and catalog._find(target.add_on_categories, cat.name) is None:
            continue
        report = add_ons.fanout_add_on_category(cat, branches=[target])
        if report["created"]:
            out["created"] += 1
        elif report["updated"]:
            out["updated"] += 1
        if report["missing_products"]:
            missing = [p for p in cat.products.all()
                       if not add_ons._target_products(target, [p])]
            out["skipped"].append(_missing_note(cat, target, missing))
    return out


def source_add_ons(branch):
    return (list(branch.add_ons.order_by("name")),
            list(branch.add_on_categories.order_by("order", "name")
                 .prefetch_related("add_ons", "products")))


# ── Registry ────────────────────────────────────────────────────────────────
# Order matters: categories before products (a product is filed under the
# target's category), products before promotions and add-ons (both point at
# the target's own products, matched by name).
SECTIONS = [
    Section("categories", "Categories",
            "Every category and group, including empty ones.",
            preview_categories, apply_categories),
    Section("products", "Products",
            "Products on sale, added or edited to match. Stock is never copied.",
            preview_products, apply_products),
    Section("stock_in", "Stock-In Dropdowns",
            "The Type list on Stock in and the till.",
            preview_stock_in, apply_stock_in),
    Section("stock_out", "Stock-Out Dropdowns",
            "The Type list on Stock out and the till.",
            preview_stock_out, apply_stock_out),
    Section("payment_types", "Payment Types",
            "The Custom Pay list on the till — made identical: same types and "
            "order, and types only the target has are deleted.",
            preview_payment_types, apply_payment_types),
    Section("promotions", "Promotions",
            "Running, scheduled and paused promotions — not ended ones.",
            preview_promotions, apply_promotions),
    Section("add_ons", "Add-ons",
            "Add-ons and add-on categories, linked to the target's own "
            "products (matched by name).",
            preview_add_ons, apply_add_ons),
]
SECTION_KEYS = [s.key for s in SECTIONS]


def context(source, sections, *, retire=True):
    """Everything read out of ``source`` once for a run over many targets."""
    ctx = {"sections": set(sections), "retire": retire}
    if {"categories", "products", "promotions"} & ctx["sections"]:
        ctx["catalogue"] = catalog.source_catalogue(source)
    ctx["removed"] = (catalog.removed_catalogue(source)
                      if "products" in ctx["sections"] and retire else [])
    if "stock_in" in ctx["sections"]:
        ctx["stock_in"] = list(StockInReason.objects.filter(branch=source))
    if "stock_out" in ctx["sections"]:
        ctx["stock_out"] = list(StockOutReason.objects.filter(branch=source))
    if "payment_types" in ctx["sections"]:
        ctx["payment_types"] = list(PaymentType.objects.filter(branch=source))
    if "promotions" in ctx["sections"]:
        ctx["promotions"] = source_promotions(source)
    if "add_ons" in ctx["sections"]:
        ctx["add_ons"], ctx["add_on_categories"] = source_add_ons(source)
    return ctx


def chosen(sections):
    return [s for s in SECTIONS if s.key in set(sections)]


def preview(source, target, ctx):
    return [(s, s.preview(source, target, ctx)) for s in chosen(ctx["sections"])]


def apply(source, target, ctx):
    return {s.key: s.apply(source, target, ctx) for s in chosen(ctx["sections"])}
