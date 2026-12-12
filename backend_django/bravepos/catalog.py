"""Copying one branch's catalogue onto another.

Products are per-branch rows: "Sexy Back Cookie" at BIO HOUSE and the one at
Silom are two records whose only connection is that somebody typed the same
name twice.  This module is the single place that knows how to make a second
branch's list match a first one's, and it backs two callers:

* the backoffice **Sync products** page, which is how a newly opened branch
  gets its menu and how a product added at one shop reaches the others;
* ``manage.py sync_products``, the same job from a terminal.

Both add what is missing, edit what is already there to match, and take off
sale what the source has removed.  Products the target sells that the source
has never had are left alone — a branch may carry items of its own.

Three things are never copied either way:

* **Stock.**  On-hand quantity is a fact about one shop's shelves — BIO HOUSE
  sits at -160 Choco Gems because deliveries were never recorded, and that
  number is meaningless anywhere else.  A new copy starts at 0.
* **Orders, movements, customers.**  Only the menu travels.
* **The source branch's own rows.**  Category and unit are resolved, and
  created if missing, *under the target*.  A copy pointing at the source's
  category would mean renaming a category at one branch silently moved a
  product at another.

Matching is by **name** only, case-insensitively — the Shopster product ID
(``barcode``) plays no part in it.  The name is unique within a branch, Removed
rows included (``product_name_unique_per_branch``), and a rename always
reaches every branch's copy (`fanout_rename`), so one name is one product
everywhere.  An edit passes the name and ID the product had *before* the save
as well, so changing both at once still finds every copy.

A product is created at every branch at once (`fanout_new_product`): on sale,
or under Removed for the branches that are not selling it yet.  "Every
branch" is `product_branches` — all of them, open or closed, except that a
product made at a test branch stays at the test branches.
"""
from __future__ import annotations

import re
import unicodedata

from . import dry_ice, sale_windows, stock_units
from .models import Branch, Category, ParentCategory, Product, StockMovement, Unit

# Copied verbatim from source to target.  Everything absent from this list is
# either identity (id, branch), a foreign key resolved per-branch below
# (category, unit), or deliberately branch-local (stock — see the docstring).
PRODUCT_FIELDS = (
    "name_th", "price", "cost", "par_level", "counter_stock", "shelf_life",
    "sku", "barcode",
    "image_url", "image_base64", "is_favorite", "tax_type",
    "active", "sort_order",
)

CATEGORY_FIELDS = ("name_th", "color", "order", "source", "active")

# A parent category's own fields.  Its name is the match key, so it is not here.
PARENT_FIELDS = ("name_th", "order")


def other_branches(branch):
    """Every other active branch, in the order the backoffice lists them."""
    qs = Branch.objects.filter(active=True).order_by("name")
    return qs.exclude(pk=branch.pk) if branch is not None else qs


def product_branches(branch):
    """The branches a product made or renamed at ``branch`` goes to.

    Every other branch, open or closed: a closed branch that missed a rename
    would come back answering to the old name, and name is what matches
    copies.  A test branch is the exception — what is made there is a test,
    so it reaches the other test branches and no real shop.
    """
    qs = Branch.objects.order_by("name")
    if branch is None:
        return qs
    qs = qs.exclude(pk=branch.pk)
    return qs.filter(is_test=True) if branch.is_test else qs


# ── Names ───────────────────────────────────────────────────────────────────
# Characters a copy-paste brings in that nobody can see: zero-width spaces and
# joiners, the word joiner, and the byte-order mark.
_INVISIBLE = re.compile("[\u200b\u200c\u200d\u2060\ufeff]")
_SPACES = re.compile(r"\s+")


def normalize_name(name):
    """``name`` the way it is stored: one form for every way of typing it.

    Thai text can arrive with the same letters in a different code-point order
    (NFC fixes that), pasted text brings invisible characters, and a double
    space or a trailing one is a different string to the database.  Each of
    those would let two rows that read the same past the name rule.
    """
    name = unicodedata.normalize("NFC", name or "")
    name = _INVISIBLE.sub("", name)
    return _SPACES.sub(" ", name).strip()


def name_taken(branch, name, exclude_pk=None):
    """The product at ``branch`` already called ``name``, or None.

    Removed products count: the name rule covers them too, so a product that
    is coming back is restored rather than added a second time.  Matched the
    way the database matches (``product_name_unique_per_branch``):
    case-insensitively, after `normalize_name`.
    """
    name = normalize_name(name)
    if not name or branch is None:
        return None
    qs = Product.objects.filter(branch=branch, name__iexact=name)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.order_by("-active").first()


def source_catalogue(branch):
    """The rows a sync would read out of ``branch``.

    Only active products travel: a product taken off sale at the source is one
    the shop has decided to stop selling, and seeding a new branch with it
    would undo that decision at the new shop.
    """
    cats = list(branch.categories.select_related("parent_category"))
    prods = list(
        branch.products.filter(active=True)
        .select_related("category", "unit")
        .prefetch_related("sale_windows", "stock_units__unit")
    )
    return cats, prods


def removed_catalogue(branch):
    """Products ``branch`` has taken off sale.

    Deliberately not folded into `source_catalogue`: these travel for the
    opposite reason. An active product travels to be *created* at the target;
    a removed one travels only to retire a copy the target already has, and
    must never be created there.

    Without this, removing a product at the source could not propagate at all —
    it simply dropped out of the payload, so the target's copy was never looked
    at and stayed on sale.
    """
    selling = branch.products.filter(active=True)
    ids = {b for b in selling.values_list("barcode", flat=True) if b}
    names = {(n or "").strip().lower() for n in selling.values_list("name", flat=True)}
    # A removed row that shares an ID or a name with one still on sale is an
    # old duplicate (a rename left behind, a double save), not a decision to
    # stop selling — retiring by it would take the live product off sale at
    # every other branch.  The ID is used here only to *skip* such a row;
    # nothing is ever matched or changed by it.
    return [
        p for p in branch.products.filter(active=False).only("id", "name", "barcode")
        if not (p.barcode and p.barcode in ids)
        and (p.name or "").strip().lower() not in names
    ]


# ── Matching ────────────────────────────────────────────────────────────────
def _find(qs, name):
    name = (name or "").strip()
    return qs.filter(name__iexact=name).first() if name else None


def find_product(qs, names=()):
    """The row in ``qs`` that is this product: by name, and only by name.

    The name is the key — unique per branch, Removed rows included, and
    renamed at every branch at once — so it is the whole match.  The Shopster
    ID plays no part in finding copies (only Grab stock sync still looks
    products up by it, until its mapping moves to names).  ``names`` is tried
    in order, so callers pass the name from before an edit first.
    """
    for name in names:
        name = normalize_name(name)
        if name:
            row = qs.filter(name__iexact=name).order_by("-active").first()
            if row is not None:
                return row
    return None


class TargetProducts:
    """Every product of one branch, loaded once, answering `find_product`
    and `barcode_taken` the way the database does.

    The Sync page previews one source against up to every branch at once.
    Asking the database per product made that ~300 queries a branch, and
    past ~55 branches the page outran the server's 60-second limit — no
    preview, no Save button.  Read-only callers pass this to `plan_product`;
    anything that writes keeps asking the database.
    """

    def __init__(self, branch):
        self.branch = branch
        self.rows = list(
            branch.products.select_related("category", "unit")
            .prefetch_related("sale_windows", "stock_units__unit")
        )

    def find(self, names=(), on_sale_only=False):
        """`find_product` from memory: by name only."""
        rows = [r for r in self.rows if r.active] if on_sale_only else self.rows
        # ``order_by("-active").first()``: an on-sale row before a removed one.
        for name in names:
            name = normalize_name(name)
            if name:
                # ``name__iexact`` — compared as Postgres does, by upper case.
                hits = [r for r in rows if (r.name or "").upper() == name.upper()]
                if hits:
                    return max(hits, key=lambda r: r.active)
        return None

    def barcode_taken(self, barcode, exclude_pk=None):
        barcode = (barcode or "").strip()
        if not barcode:
            return None
        return next((r for r in self.rows if r.active and r.barcode == barcode
                     and r.pk != exclude_pk), None)


def barcode_taken(branch, barcode, exclude_pk=None):
    """The on-sale product at ``branch`` already using ``barcode``, or None.

    The Shopster product ID is unique among a branch's on-sale products
    (``product_barcode_unique_on_sale``); this is the check every writer makes
    first, so the database constraint is a backstop and not an error page.
    """
    barcode = (barcode or "").strip()
    if not barcode or branch is None:
        return None
    qs = Product.objects.filter(branch=branch, barcode=barcode, active=True)
    if exclude_pk is not None:
        qs = qs.exclude(pk=exclude_pk)
    return qs.first()


def _diff(dest, src, fields):
    return [f for f in fields if getattr(dest, f) != getattr(src, f)]


# ── Copying ─────────────────────────────────────────────────────────────────
def upsert_category(target, cat, *, update_existing):
    """Give ``target`` a category matching ``cat``.  Returns (row, action, changed)."""
    dest = _find(target.categories, cat.name)
    if dest is None:
        dest = Category(branch=target, name=cat.name)
        for field in CATEGORY_FIELDS:
            setattr(dest, field, getattr(cat, field))
        dest.save()
        return dest, "created", []

    if not update_existing:
        return dest, "skipped", []

    changed = _diff(dest, cat, CATEGORY_FIELDS)
    if changed:
        for field in changed:
            setattr(dest, field, getattr(cat, field))
        dest.save(update_fields=changed)
        return dest, "updated", changed
    return dest, "skipped", []


def upsert_parent(target, parent, *, update_existing):
    """Give ``target`` a parent category matching ``parent``, by name.
    Returns (row, action, changed) like `upsert_category`."""
    dest = _find(target.parent_categories, parent.name)
    if dest is None:
        dest = ParentCategory(branch=target, name=parent.name)
        for field in PARENT_FIELDS:
            setattr(dest, field, getattr(parent, field))
        dest.save()
        return dest, "created", []

    if not update_existing:
        return dest, "skipped", []

    changed = _diff(dest, parent, PARENT_FIELDS)
    if changed:
        for field in changed:
            setattr(dest, field, getattr(parent, field))
        dest.save(update_fields=changed)
        return dest, "updated", changed
    return dest, "skipped", []


def _file_under(dest_cat, dest_parent, *, overwrite):
    """File ``dest_cat`` under ``dest_parent``.  Without ``overwrite`` only an
    ungrouped category is filed — one the target branch has already put in a
    group of its own stays there.  Returns True if it moved."""
    if dest_parent is None or dest_cat.parent_category_id == dest_parent.pk:
        return False
    if dest_cat.parent_category_id is not None and not overwrite:
        return False
    dest_cat.parent_category = dest_parent
    dest_cat.save(update_fields=["parent_category"])
    return True


def unit_for(target, unit):
    """Reuse a shop-wide unit; recreate a branch-scoped one under ``target``."""
    if unit is None or unit.branch_id is None:
        return unit
    dest = _find(target.units, unit.name)
    if dest is None:
        dest = Unit.objects.create(
            branch=target, name=unit.name, order=unit.order, active=unit.active,
        )
    return dest


# ── Buying units (dry-ice, test branches only) ──────────────────────────────
def _buy_units_travel(product, target):
    """Buying units (``ProductStockUnit``) go along only between branches that
    use them (``dry_ice.enabled_for``); anywhere else a copy's rows are left
    exactly as they are."""
    return dry_ice.enabled_for(product.branch) and dry_ice.enabled_for(target)


def _buy_unit_pairs(product):
    return sorted(((r.unit.name or "").strip().lower(), r.factor)
                  for r in product.stock_units.all())


def _buy_unit_label(product):
    return ", ".join(f"{r.unit.name} ×{r.factor}" for r in sorted(
        product.stock_units.all(), key=lambda r: (r.factor, r.unit.name)))


def copy_buy_units(target, product, dest):
    """Give ``dest`` (``target``'s copy) ``product``'s buying units, each unit
    resolved under ``target`` the way the product's own unit is
    (`unit_for`).  One that would be the copy's own unit is left out."""
    if not _buy_units_travel(product, target):
        return False
    pairs, seen = [], set()
    for row in product.stock_units.all():
        unit = unit_for(target, row.unit)
        if unit is None or unit.pk == dest.unit_id or unit.pk in seen:
            continue
        seen.add(unit.pk)
        pairs.append((unit, row.factor))
    return stock_units.replace(dest, pairs)


def _copy_movement(product, type_, qty, was=None):
    """The stock a catalogue copy set, on record.  A copy that moves stock
    without a movement leaves a change nothing else can see."""
    note = "Catalogue copy" if was is None else f"Catalogue copy (was {was})"
    StockMovement.objects.create(
        branch=product.branch, product=product, product_name=product.name,
        type=type_, qty=qty, note=note, created_by="Catalogue copy",
    )


def upsert_product(target, prod, category, *, update_existing, copy_stock=False):
    """Give ``target`` a product matching ``prod``.  Returns (row, action, changed)."""
    dest = find_product(target.products, [prod.name])
    if dest is None:
        unit = unit_for(target, prod.unit)
        dest = Product(branch=target, name=prod.name)
        for field in PRODUCT_FIELDS:
            setattr(dest, field, getattr(prod, field))
        dest.category = category
        dest.unit = unit
        dest.stock = prod.stock if copy_stock else 0
        dest.save()
        if dest.stock:
            _copy_movement(dest, "in" if dest.stock > 0 else "adjust", dest.stock)
        copy_buy_units(target, prod, dest)
        return dest, "created", []

    if not update_existing:
        # The whole point of the page: a product this branch already has keeps
        # its own price, cost, photo and stock.  Nothing is touched.
        return dest, "skipped", []

    unit = unit_for(target, prod.unit)
    fields = list(PRODUCT_FIELDS) + (["stock"] if copy_stock else [])
    changed = _diff(dest, prod, fields)
    if dest.category_id != (category.pk if category else None):
        changed.append("category")
    if dest.unit_id != (unit.pk if unit else None):
        changed.append("unit")

    if changed:
        stock_before = dest.stock
        for field in changed:
            if field == "category":
                dest.category = category
            elif field == "unit":
                dest.unit = unit
            else:
                setattr(dest, field, getattr(prod, field))
        # update_fields so a sync cannot clobber a column it was not asked to
        # touch — notably stock, edited from the POS while this runs.
        dest.save(update_fields=changed)
        if "stock" in changed:
            _copy_movement(dest, "adjust", dest.stock, was=stock_before)
    if copy_buy_units(target, prod, dest):
        changed.append("stock_units")
    if changed:
        return dest, "updated", changed
    return dest, "skipped", []


def retire_removed(target, removed):
    """Take off sale at ``target`` the products the source has removed.

    Matched by name, the way `upsert_product` matches, so this retires
    the same row an earlier sync would have created — no more.

    Only rows already on sale are touched, and nothing is ever created: a
    product the target never had is not this sync's business. Reversible from
    the target branch's own Removed view, like any other removal.
    """
    retired = []
    for prod in removed:
        dest = find_product(target.products.filter(active=True), [prod.name])
        if dest is None:
            continue
        dest.active = False
        dest.save(update_fields=["active"])
        retired.append(dest.name)
    return retired


def restore_on_sale(target, prods):
    """Put back on sale at ``target`` its removed copies of ``prods`` — the
    products the source sells.  The other half of `retire_removed`: the Sync
    page's on-sale box makes each target's on/off match the source's, both
    ways.

    The copy is the one `find_product` finds (by name) — not
    just any removed row with a matching ID, which could be an old duplicate
    beside a copy already on sale.  Restored the way Restore does it, so its
    own dates do not take it straight back off, and filed under its category
    if it has none yet.  A copy whose Shopster ID a different on-sale product
    there holds is left removed and reported.

    Returns ``(restored, conflicts)``, lists of names.  Nothing is created.
    """
    restored, conflicts = [], []
    for prod in prods:
        dest = find_product(target.products, [prod.name])
        if dest is None or dest.active:
            continue
        if barcode_taken(target, dest.barcode, exclude_pk=dest.pk):
            conflicts.append(dest.name)
            continue
        sale_windows.restore(dest)
        dest.save(update_fields=["active", "removed_by_schedule"])
        _file_copy(dest, prod, target)
        restored.append(dest.name)
    return restored, conflicts


def copy_catalogue(source, target, *, update_existing=False, copy_stock=False,
                   catalogue=None, removed=None, retire=False, mirror=False):
    """Copy ``source``'s catalogue onto ``target``.  Returns a per-item report.

    ``mirror`` is the Sync products page: every source product is added or
    edited to match through `push_product` (by name), exactly
    as "Sync to all branches" does for one product.  Without it this is the
    older ``manage.py sync_products`` behaviour, kept for that command.

    ``catalogue`` is the ``(cats, prods)`` pair from `source_catalogue`, passed
    in when several targets are being done in one go so the source is read once
    rather than once per branch.

    The caller wraps this in a transaction: a half-copied catalogue is worse
    than none, because nothing on screen tells you where it stopped.
    """
    cats, prods = catalogue if catalogue is not None else source_catalogue(source)
    report = {"branch": target, "categories": [], "products": []}

    # Parents first, so each category can be filed under the target's copy of
    # its parent.  Only the parents some travelling category sits under go —
    # an empty group is not part of the menu.
    parent_map = {}
    for cat in cats:
        parent = cat.parent_category
        if parent is not None and parent.id not in parent_map:
            parent_map[parent.id], _, _ = upsert_parent(
                target, parent, update_existing=update_existing,
            )

    cat_map = {}
    for cat in cats:
        dest, action, changed = upsert_category(
            target, cat, update_existing=update_existing,
        )
        if _file_under(dest, parent_map.get(cat.parent_category_id),
                       overwrite=update_existing or action == "created"):
            changed = [*changed, "parent_category"]
            if action == "skipped":
                action = "updated"
        cat_map[cat.id] = dest
        report["categories"].append(
            {"name": cat.name, "action": action, "changed": changed},
        )

    for prod in prods:
        if mirror:
            action, changes = push_product(target, prod)
            report["products"].append({
                "name": prod.name,
                "action": {"create": "created", "update": "updated",
                           "same": "skipped"}.get(action, action),
                "changed": [f for f, _, _ in changes],
            })
            continue
        dest, action, changed = upsert_product(
            target, prod, cat_map.get(prod.category_id) if prod.category_id else None,
            update_existing=update_existing, copy_stock=copy_stock,
        )
        report["products"].append(
            {"name": prod.name, "action": action, "changed": changed},
        )

    report["retired"] = retire_removed(target, removed or []) if retire else []
    # Mirror only: the page's box matches on-sale status both ways.  The
    # management command keeps its older one-way retire.
    report["restored"], report["restore_conflicts"] = (
        restore_on_sale(target, prods) if retire and mirror else ([], []))

    return report


# ── Preview ─────────────────────────────────────────────────────────────────
def preview(source, target, catalogue=None, removed=None, restore=False):
    """What a sync would do to ``target``, writing nothing.

    Names the products and, for an edit, what changes on each — "18 products
    will be updated" is not something an admin can check, and this page writes
    to branches nobody is looking at.  Built from `plan_product`, the same
    function the sync acts on.
    """
    cats, prods = catalogue if catalogue is not None else source_catalogue(source)
    rows = TargetProducts(target)
    have_cats = {
        n.strip().lower()
        for n in target.categories.values_list("name", flat=True) if n
    }
    have_parents = {
        n.strip().lower()
        for n in target.parent_categories.values_list("name", flat=True) if n
    }
    parents = {c.parent_category.name for c in cats if c.parent_category_id}

    adding, updating, conflicts, restoring, same = [], [], [], [], 0
    for prod in prods:
        dest, action, changes = plan_product(target, prod, rows=rows)
        if restore and dest is not None and not dest.active:
            restoring.append(dest.name)
        if action == "create":
            adding.append(prod.name)
        elif action == "update":
            updating.append({"name": prod.name, "changes": describe_changes(changes)})
        elif action == "conflict":
            conflicts.append(prod.name)
        else:
            same += 1

    retiring = [
        p.name for p in (removed or [])
        if rows.find([p.name], on_sale_only=True) is not None
    ]

    return {
        "branch": target,
        "adding": adding,
        "updating": updating,
        "conflicts": conflicts,
        "retiring": retiring,
        "restoring": restoring,
        "already": same,
        "categories_adding": [
            c.name for c in cats if (c.name or "").strip().lower() not in have_cats
        ],
        "parents_adding": sorted(
            n for n in parents if (n or "").strip().lower() not in have_parents
        ),
        "product_total": len(rows.rows),
    }


# ── One product, every branch ───────────────────────────────────────────────
# What an *edit* carries to the other branches' copies: everything on the
# product form except the two numbers that describe one shop's shelves.  Stock
# is what a cashier is counting right now, and a par level is tuned to how fast
# one shop sells — neither means anything at another branch.  Category and unit
# travel too, but as foreign keys they are resolved under each target rather
# than copied, so they are handled beside this list, not in it.  On-sale status
# is not here either: removing a product is its own button, not a save, and
# `fanout_active` is what carries it.
FANOUT_FIELDS = (
    "name", "barcode", "price", "cost", "name_th", "sku", "tax_type",
    "is_favorite", "image_url", "image_base64", "shelf_life",
)

# How a change reads in the Sync page's preview.  Photos are compared but not
# printed: a base64 image is not something to show in a table cell.
FIELD_LABELS = {
    "name": "name", "barcode": "Shopster ID", "price": "price", "cost": "cost",
    "name_th": "description", "sku": "SKU", "tax_type": "tax",
    "is_favorite": "favourite", "image_url": "photo", "image_base64": "photo",
    "shelf_life": "shelf life", "category": "category", "unit": "unit",
    "sale_windows": "sale dates", "stock_units": "buying units",
}
_QUIET_FIELDS = {"image_url", "image_base64", "sale_windows"}


def _windows(product):
    return sorted(
        ((w.launch_date, w.discontinue_date) for w in product.sale_windows.all()),
        key=lambda pair: (str(pair[0]), str(pair[1])),
    )


def _label(row, attr):
    obj = getattr(row, attr) if getattr(row, f"{attr}_id") else None
    return obj.name if obj is not None else ""


def plan_product(target, product, *, previous_name=None, rows=None):
    """What pushing ``product`` to ``target`` would do — writing nothing.

    Returns ``(dest, action, changes)``.  ``action`` is ``"create"``,
    ``"update"``, ``"same"``, ``"skip"`` (an off-sale product the target never
    had: it is never born dead somewhere else) or ``"conflict"`` (the target
    already sells a *different* product under this Shopster ID).  ``changes``
    is a list of ``(field, before, after)``.

    `push_product` acts on exactly this, so the Sync page's preview and the
    sync itself cannot disagree.  ``rows`` (a `TargetProducts` of
    ``target``) answers the lookups from memory, for a read-only caller.
    """
    names = [previous_name, product.name]
    dest = rows.find(names) if rows is not None else find_product(target.products, names)
    if dest is None:
        if not product.active:
            return None, "skip", []
        return None, "create", []

    changes = [(f, getattr(dest, f), getattr(product, f))
               for f in FANOUT_FIELDS if getattr(dest, f) != getattr(product, f)]
    for attr in ("category", "unit"):
        before, after = _label(dest, attr), _label(product, attr)
        if before.strip().lower() != after.strip().lower():
            changes.append((attr, before, after))
    if _windows(dest) != _windows(product):
        changes.append(("sale_windows", "", ""))
    if _buy_units_travel(product, target) and _buy_unit_pairs(dest) != _buy_unit_pairs(product):
        changes.append(("stock_units", _buy_unit_label(dest), _buy_unit_label(product)))

    taken = rows.barcode_taken if rows is not None else (
        lambda code, exclude_pk: barcode_taken(target, code, exclude_pk=exclude_pk))
    if any(f == "barcode" for f, _, _ in changes) and dest.active and taken(
            product.barcode, exclude_pk=dest.pk):
        return dest, "conflict", changes
    # Found under the name from before a rename, while the target already has
    # a different row with the new one: renaming the copy would break the
    # name rule.
    if any(f == "name" for f, _, _ in changes) and name_taken(
            target, product.name, exclude_pk=dest.pk):
        return dest, "conflict", changes
    return dest, ("update" if changes else "same"), changes


def describe_changes(changes):
    """``[(field, before, after)]`` as short phrases for the preview."""
    out, seen = [], set()
    for field, before, after in changes:
        label = FIELD_LABELS.get(field, field)
        if label in seen:
            continue
        seen.add(label)
        if field in _QUIET_FIELDS:
            out.append(f"{label} changed")
        else:
            out.append(f"{label} {before if before not in (None, '') else '—'} → "
                       f"{after if after not in (None, '') else '—'}")
    return out


def push_product(target, product, *, previous_name=None):
    """Make ``target``'s copy of ``product`` match it.  Returns ``(action, changes)``.

    Creates the copy if the target has none, otherwise overwrites
    `FANOUT_FIELDS`, category, unit and sale dates — never stock, par level or
    the counter minimum, which are each shop's own.  A ``"conflict"`` writes
    nothing.  The caller owns the transaction.
    """
    dest, action, changes = plan_product(
        target, product,
        previous_name=previous_name,
    )
    if action in ("skip", "conflict"):
        return action, changes

    windows = _windows(product)
    category = None
    if product.category_id:
        category, _, _ = upsert_category(
            target, product.category, update_existing=False,
        )

    if action == "create":
        dest, _, _ = upsert_product(target, product, category, update_existing=False)
        sale_windows.replace(dest, windows)
        sale_windows.apply(dest)
        return action, changes

    if action == "same":
        return action, changes

    unit = unit_for(target, product.unit)
    fields = [f for f, _, _ in changes if f in FANOUT_FIELDS]
    for field in fields:
        setattr(dest, field, getattr(product, field))
    if dest.category_id != (category.pk if category else None):
        dest.category = category
        fields.append("category")
    if dest.unit_id != (unit.pk if unit else None):
        dest.unit = unit
        fields.append("unit")
    if fields:
        # update_fields, so this cannot clobber a column it was not asked to
        # touch — stock above all, which a cashier may be moving now.
        dest.save(update_fields=fields)
    copy_buy_units(target, product, dest)
    sale_windows.replace(dest, windows)
    sale_windows.apply(dest)
    return action, changes


def fanout_product(product, *, previous_name=None, branches=None):
    """Push one product out to every other branch (`product_branches`).  Returns a report.

    The product form's and Quick edit's "Sync to all branches".  Each branch's
    copy is found by name — the one from *before* this save first, so a
    rename lands on the copies that already exist instead of adding a second
    row beside them.  See
    `push_product` for what is written.

    The caller wraps this and the product's own save in one transaction,
    because a fan-out that half ran is worse than none.
    """
    report = {"created": [], "updated": [], "unchanged": [], "conflicts": []}
    targets = product_branches(product.branch) if branches is None else branches
    for target in targets:
        action, _ = push_product(
            target, product, previous_name=previous_name,
        )
        if action == "create":
            report["created"].append(target.name)
        elif action == "update":
            report["updated"].append(target.name)
        elif action == "conflict":
            report["conflicts"].append(target.name)
        elif action == "same":
            report["unchanged"].append(target.name)
    return report


def fanout_parent(parent, *, previous_name=None, branches=None):
    """The parent category form's "Sync to all branches".  Returns a report.

    At every other active branch: the parent with this name is created, or
    renamed and updated to match (``previous_name`` finds it through a rename,
    as in `fanout_product`).  Then each category filed under ``parent`` here is
    looked up by name at that branch and filed under its copy.  A category the
    branch does not have is not created — that is the Sync products page's job
    — and categories the branch has under this parent but this branch does not
    are left where they are: this only adds to a group, never empties one.

    The caller wraps this and the parent's own save in one transaction.
    """
    report = {"created": [], "updated": [], "unchanged": [], "filed": 0}
    targets = other_branches(parent.branch) if branches is None else branches
    children = list(parent.categories.values_list("name", flat=True))

    for target in targets:
        dest = None
        for name in (previous_name, parent.name):
            dest = _find(target.parent_categories, name)
            if dest is not None:
                break

        if dest is None:
            dest, _, _ = upsert_parent(target, parent, update_existing=False)
            created, changed = True, []
        else:
            created = False
            changed = _diff(dest, parent, ("name", *PARENT_FIELDS))
            for field in changed:
                setattr(dest, field, getattr(parent, field))
            if changed:
                dest.save(update_fields=changed)

        filed = 0
        for name in children:
            cat = _find(target.categories, name)
            if cat is not None and _file_under(cat, dest, overwrite=True):
                filed += 1
        report["filed"] += filed

        if created:
            report["created"].append(target.name)
        elif changed or filed:
            report["updated"].append(target.name)
        else:
            report["unchanged"].append(target.name)

    return report


def fanout_category(category, *, previous_name=None, branches=None):
    """The category form's "Sync to all branches".  Returns a report.

    At every other active branch the category with this name is created, or
    renamed and updated to match — ``previous_name`` finds it through a
    rename, as in `fanout_product`.  Its parent follows too: filed under that
    branch's parent of the same name (created there if missing, as
    `fanout_parent` would), or ungrouped if it is ungrouped here.  Products are
    not touched; they keep pointing at the same category row, which is now
    renamed or recoloured in place.

    The caller wraps this and the category's own save in one transaction.
    """
    report = {"created": [], "updated": [], "unchanged": []}
    targets = other_branches(category.branch) if branches is None else branches
    parent = category.parent_category

    for target in targets:
        dest = None
        for name in (previous_name, category.name):
            dest = _find(target.categories, name)
            if dest is not None:
                break

        if dest is None:
            dest, _, _ = upsert_category(target, category, update_existing=False)
            created, changed = True, []
        else:
            created = False
            changed = _diff(dest, category, ("name", *CATEGORY_FIELDS))
            for field in changed:
                setattr(dest, field, getattr(category, field))
            if changed:
                dest.save(update_fields=changed)

        dest_parent = None
        if parent is not None:
            dest_parent, _, _ = upsert_parent(target, parent, update_existing=False)
        if dest.parent_category_id != (dest_parent.pk if dest_parent else None):
            dest.parent_category = dest_parent
            dest.save(update_fields=["parent_category"])
            changed.append("parent_category")

        if created:
            report["created"].append(target.name)
        elif changed:
            report["updated"].append(target.name)
        else:
            report["unchanged"].append(target.name)

    return report


def fanout_active(product, *, branches=None):
    """Carry ``product``'s on-sale status to the other branches' copies.

    The Remove and Restore buttons' "at all branches too" box.  Only copies
    that exist are touched: removing never needs to create anything, and a
    restore that created rows would be the Sync page's job done by the wrong
    button.  Matched by name, the way every other sync here
    matches.  A restore is skipped (``conflicts``) at a branch already selling
    a different product under the same ID.
    """
    report = {"updated": [], "unchanged": [], "conflicts": []}
    targets = product_branches(product.branch) if branches is None else branches
    for target in targets:
        dest = find_product(target.products, [product.name])
        if dest is None:
            continue
        if dest.active == product.active:
            report["unchanged"].append(target.name)
            continue
        if product.active and barcode_taken(target, dest.barcode, exclude_pk=dest.pk):
            report["conflicts"].append(target.name)
            continue
        if product.active:
            # Restored the way the original was, so the copy's own dates do
            # not take it straight back off sale.
            sale_windows.restore(dest)
            _file_copy(dest, product, target)
        else:
            dest.active = False
            dest.removed_by_schedule = False
        dest.save(update_fields=["active", "removed_by_schedule"])
        report["updated"].append(target.name)
    return report


# ── A new product, every branch ─────────────────────────────────────────────
def _file_copy(dest, product, target, *, create_category=True):
    """Put ``dest`` (a copy at ``target``) in ``product``'s category, if it has
    none yet.

    A copy made under Removed is filed only under a category the target
    already has (``create_category=False``): the till lists every category,
    so making one for a product nobody there sells would put an empty tab on
    that shop's Sale screen.  When the copy goes on sale the category comes
    with it.  Saves only the category column.
    """
    if dest.category_id or not product.category_id:
        return
    if create_category:
        category, _, _ = upsert_category(target, product.category, update_existing=False)
    else:
        category = _find(target.categories, product.category.name)
    if category is not None:
        dest.category = category
        dest.save(update_fields=["category"])


def _create_copy(target, product, *, on_sale, windows):
    """A new row at ``target`` copying ``product``: on sale, or under Removed.

    Stock starts at 0 (it is a fact about one shop's shelves).  Everything else
    in `PRODUCT_FIELDS` is copied, and the sale dates with it.
    """
    dest = Product(branch=target, name=product.name)
    for field in PRODUCT_FIELDS:
        setattr(dest, field, getattr(product, field))
    dest.unit = unit_for(target, product.unit)
    dest.stock = 0
    dest.active = on_sale
    dest.removed_by_schedule = False
    dest.save()
    copy_buy_units(target, product, dest)
    _file_copy(dest, product, target, create_category=on_sale)
    sale_windows.replace(dest, windows)
    if on_sale:
        sale_windows.apply(dest)
    return dest


def fanout_new_product(product, *, on_sale, on_sale_at=None, branches=None):
    """Make a just-created ``product`` exist at every other branch.

    The Add product pop-up's ticks: ``on_sale_at`` is the ids (as strings) of
    the branches ticked to sell it; when it is None, ``on_sale`` says the same
    for every branch at once.  "Ticked" below means that.  At each branch of
    `product_branches`:

    * no product by this name → a copy is created, on sale when ticked and
      under Removed when not;
    * a removed one by this name → restored when ticked, left alone when not;
    * one already on sale → left alone; it keeps its own price, cost and
      photo.  Only the name has to match.

    A copy that cannot go on sale because that branch already sells a
    different product under this Shopster ID is created (or left) under
    Removed and reported in ``conflicts``.

    Returns ``{"on_sale": [...], "removed": [...], "restored": [...],
    "unchanged": [...], "conflicts": [...]}`` of branch names.  The caller
    wraps this and the product's own save in one transaction.
    """
    report = {"on_sale": [], "removed": [], "restored": [], "unchanged": [],
              "conflicts": []}
    targets = product_branches(product.branch) if branches is None else branches
    windows = _windows(product)
    for target in targets:
        ticked = on_sale if on_sale_at is None else str(target.pk) in on_sale_at
        dest = name_taken(target, product.name)
        if dest is None:
            blocked = ticked and barcode_taken(target, product.barcode) is not None
            _create_copy(target, product, on_sale=ticked and not blocked,
                         windows=windows)
            if blocked:
                report["conflicts"].append(target.name)
            else:
                report["on_sale" if ticked else "removed"].append(target.name)
            continue

        if dest.name != product.name:
            # Same name in another case or spacing: the copy takes this one.
            dest.name = product.name
            dest.save(update_fields=["name"])

        if dest.active or not ticked:
            report["unchanged"].append(target.name)
            continue
        if barcode_taken(target, dest.barcode, exclude_pk=dest.pk):
            report["conflicts"].append(target.name)
            continue
        sale_windows.restore(dest)
        dest.save(update_fields=["active", "removed_by_schedule"])
        _file_copy(dest, product, target)
        report["restored"].append(target.name)
    return report


# ── A rename, every branch ──────────────────────────────────────────────────
def _copies_named(product, name, branches=None):
    """``[(target, row)]``: each other branch's product called ``name``."""
    targets = product_branches(product.branch) if branches is None else branches
    name = normalize_name(name)
    out = []
    for target in targets:
        row = name_taken(target, name)
        if row is not None:
            out.append((target, row))
    return out


def rename_blockers(product, previous_name, branches=None):
    """Branches where renaming ``previous_name`` → ``product.name`` would
    break the name rule: they already have a *different* product under the new
    name.  A branch whose own copy is the one answering to the new name (a
    change of case, say) is not one.  Empty when the rename can go ahead.
    """
    if not previous_name or normalize_name(previous_name) == product.name:
        return []
    copies = dict(_copies_named(product, previous_name, branches))
    blocked = []
    targets = product_branches(product.branch) if branches is None else branches
    for target in targets:
        holder = name_taken(target, product.name)
        if holder is None:
            continue
        mine = copies.get(target)
        if mine is None or holder.pk != mine.pk:
            blocked.append(target.name)
    return blocked


def fanout_rename(product, previous_name, branches=None):
    """Give every branch's copy of ``product`` its new name.  Returns the
    names of the branches whose copy was renamed.

    Every copy answering to ``previous_name`` is renamed, on sale or Removed
    and at open or closed branches alike: a copy left on the old name would
    stop matching, and its old name would be free for a different product.
    Only the name changes, plus the production request lines of requests that
    are still open, which follow the product to its new name
    (`production.follow_rename`) so the kitchen keeps counting it as one
    product.  Call `rename_blockers` first; the database refuses what it would
    have reported.  The caller owns the transaction.
    """
    if not previous_name or previous_name == product.name:
        return []
    renamed = []
    moved_ids = [product.pk]
    for target, row in _copies_named(product, previous_name, branches):
        if row.name == product.name:
            continue
        row.name = product.name
        row.save(update_fields=["name"])
        renamed.append(target.name)
        moved_ids.append(row.pk)
    from .production import follow_rename  # production imports catalog lazily too
    follow_rename(moved_ids, product.name)
    return renamed
