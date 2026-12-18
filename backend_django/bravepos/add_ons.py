"""Add-ons: priced extras sold on a product line (SilomPOS "Add-on").

An add-on belongs to one branch.  Add-on categories group them and are linked
to products; the till asks for a pick from each category of a product when it
is tapped.  A sale stores each chosen add-on as its own OrderItem under the
line it was added to (see ``orders._create_add_on_lines``), so every
price × qty total already includes add-on money and stock never moves.

This module holds what more than one caller needs: the till's feed, ordering a
bill's lines with add-ons under their parents, and carrying an add-on or a
category to the other branches ("Sync to all branches").
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import Decimal

from django.db.models import Count, Prefetch

from .catalog import _diff, _find, find_product, other_branches
from .models import AddOn, AddOnCategory, Product

ADD_ON_FIELDS = ("name_th", "cost", "price", "order", "active")
CATEGORY_FIELDS = ("name_th", "min_select", "max_select", "order", "active")


# ── A bill's lines ──────────────────────────────────────────────────────────
def under_parents(lines, get_id, get_parent):
    """``lines`` with every add-on line moved to just after its parent.

    Lines keep their order otherwise.  An add-on line whose parent is not in
    ``lines`` stays where it is rather than vanishing."""
    lines = list(lines)
    ids = {get_id(line) for line in lines}
    children = defaultdict(list)
    top = []
    for line in lines:
        parent = get_parent(line)
        if parent and parent in ids:
            children[parent].append(line)
        else:
            top.append(line)
    out = []
    for line in top:
        out.append(line)
        out.extend(children.get(get_id(line), ()))
    return out


def order_lines(order):
    """An Order's items, each followed by its add-on lines.  Uses
    ``order.items.all()`` so a prefetch is honoured."""
    return under_parents(order.items.all(), lambda it: it.pk, lambda it: it.parent_id)


def add_on_lines_total(items):
    """Money of the add-on lines among ``items`` (OrderItems)."""
    return sum((it.price * it.qty for it in items if it.parent_id), Decimal(0))


# ── Which branches have add-ons ─────────────────────────────────────────────
def enabled_for(branch) -> bool:
    """Add-ons are switched on at every branch (since 2026-12-01; test
    branches only before that).  This is the one switch: the till feed, the
    backoffice add-on pages, the product form's tab and "Sync to all
    branches" all ask it.  A till at a branch it says no to gets an empty
    feed, so it never shows the picker and sells exactly as before."""
    return branch is not None


def sync_targets(branch):
    """The branches "Sync to all branches" writes to: the other active
    branches that have add-ons switched on (all of them today)."""
    return [b for b in other_branches(branch) if enabled_for(b)]


# ── The till's feed ─────────────────────────────────────────────────────────
def till_feed(branch):
    """The branch's active add-on categories that offer something, each with
    its active add-ons and the products it is linked to.  Empty at a branch
    without add-ons (``enabled_for``)."""
    if not enabled_for(branch):
        return []
    cats = (
        AddOnCategory.objects.filter(branch=branch, active=True)
        .prefetch_related("add_ons", "products")
        .order_by("order", "name")
    )
    feed = []
    for c in cats:
        add_ons = [a for a in c.add_ons.all() if a.active]
        products = [str(p.id) for p in c.products.all() if p.active]
        if not add_ons or not products:
            continue
        add_ons.sort(key=lambda a: (a.order, a.name.lower()))
        feed.append({
            "id": str(c.id),
            "name": c.name,
            "name_th": c.name_th,
            "min_select": c.min_select,
            "max_select": c.max_select,
            "add_ons": [
                {"id": str(a.id), "name": a.name, "name_th": a.name_th,
                 "price": str(a.price)}
                for a in add_ons
            ],
            "product_ids": products,
        })
    return feed


# ── Sync to all branches ────────────────────────────────────────────────────
def _report():
    return {"created": [], "updated": [], "unchanged": []}


def _file(report, target, created, changed):
    if created:
        report["created"].append(target.name)
    elif changed:
        report["updated"].append(target.name)
    else:
        report["unchanged"].append(target.name)


def _upsert_add_on(target, add_on, previous_name=None):
    """``target``'s copy of ``add_on``, found by (previous) name, created or
    brought into line.  Returns ``(row, created, changed_fields)``."""
    dest = None
    for name in (previous_name, add_on.name):
        dest = _find(target.add_ons, name)
        if dest is not None:
            break
    if dest is None:
        dest = AddOn.objects.create(
            branch=target, name=add_on.name,
            **{f: getattr(add_on, f) for f in ADD_ON_FIELDS},
        )
        return dest, True, []
    changed = _diff(dest, add_on, ("name", *ADD_ON_FIELDS))
    for field in changed:
        setattr(dest, field, getattr(add_on, field))
    if changed:
        dest.save(update_fields=[*changed, "updated_at"])
    return dest, False, changed


def fanout_add_on(add_on, *, previous_name=None, branches=None):
    """The add-on form's "Sync to all branches": at every other branch with
    add-ons (``sync_targets``)
    the add-on with this name (or ``previous_name``) is created or updated to
    match.  Which categories it sits in is left to the category form."""
    report = _report()
    targets = sync_targets(add_on.branch) if branches is None else branches
    for target in targets:
        _, created, changed = _upsert_add_on(target, add_on, previous_name)
        _file(report, target, created, changed)
    return report


def _target_products(target, products):
    """``target``'s own copies of ``products``, matched by name."""
    qs = target.products.filter(active=True)
    found = []
    for p in products:
        dest = find_product(qs, names=[p.name])
        if dest is not None:
            found.append(dest)
    return found


def fanout_add_on_category(category, *, previous_name=None, branches=None):
    """The category form's "Sync to all branches".  At every other branch
    with add-ons (``sync_targets``) the category with this name (or ``previous_name``) is created or
    updated to match, its add-ons copied there too, and it is linked to that
    branch's own copies of the linked products.  A product the branch does
    not sell is skipped — the report says how many."""
    report = _report()
    report["missing_products"] = {}
    targets = sync_targets(category.branch) if branches is None else branches
    add_ons = list(category.add_ons.all())
    products = list(category.products.all())

    for target in targets:
        dest = None
        for name in (previous_name, category.name):
            dest = _find(target.add_on_categories, name)
            if dest is not None:
                break
        if dest is None:
            dest = AddOnCategory.objects.create(
                branch=target, name=category.name,
                **{f: getattr(category, f) for f in CATEGORY_FIELDS},
            )
            created, changed = True, []
        else:
            created = False
            changed = _diff(dest, category, ("name", *CATEGORY_FIELDS))
            for field in changed:
                setattr(dest, field, getattr(category, field))
            if changed:
                dest.save(update_fields=[*changed, "updated_at"])

        dest_add_ons = [_upsert_add_on(target, a)[0] for a in add_ons]
        if set(dest.add_ons.values_list("pk", flat=True)) != {a.pk for a in dest_add_ons}:
            dest.add_ons.set(dest_add_ons)
            changed.append("add_ons")

        dest_products = _target_products(target, products)
        if len(dest_products) < len(products):
            report["missing_products"][target.name] = len(products) - len(dest_products)
        if set(dest.products.values_list("pk", flat=True)) != {p.pk for p in dest_products}:
            dest.products.set(dest_products)
            changed.append("products")

        _file(report, target, created, changed)
    return report


# ── The product form's Add-ons tab ──────────────────────────────────────────
def product_tab(product, branch):
    """``(the branch's add-on categories, ids of those linked to product)``."""
    if not enabled_for(branch):
        return [], set()
    cats = (AddOnCategory.objects.filter(branch=branch)
            .annotate(n_add_ons=Count("add_ons"))
            .prefetch_related(
                Prefetch("add_ons", queryset=AddOn.objects.order_by("name")),
                # Names only: the card says which products a category is on,
                # since many share a name ("Size").
                Prefetch("products", queryset=Product.objects.only("id", "name").order_by("name")))
            .order_by("order", "name"))
    linked = set(product.addon_categories.values_list("pk", flat=True)) if product.pk else set()
    return cats, linked


def save_product_tab(product, post):
    """Link ``product`` to exactly the categories ticked on its form, its own
    branch's only.  A POST without the tab (``addon_tab`` absent — the bulk
    editor, an old open tab) leaves the links alone."""
    if not post.get("addon_tab") or not enabled_for(product.branch):
        return
    ids = []
    for raw in post.getlist("addon_categories"):
        try:
            ids.append(uuid.UUID(raw))
        except ValueError:
            pass
    product.addon_categories.set(
        AddOnCategory.objects.filter(branch_id=product.branch_id, id__in=ids))
