"""Add-ons and add-on categories — the SilomPOS "Add-on" / "Add-on Category"
pages, under the Catalogue.

Both are branch-scoped.  Every view reaches a row only through the branch in
the header picker, so a URL for another branch's row is a 404 rather than an
edit the picker does not show.  "Sync to all branches" carries a save to every
other active branch (bravepos.add_ons).
"""
from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Max, Prefetch, Q, Sum
from django.db.models.functions import Coalesce
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from bravepos import add_ons as add_on_rules
from bravepos.models import AddOn, AddOnCategory, Order, OrderItem, Product

from .views import (
    _common_filters, _csv_num, _csv_response, _date_window,
    _fanout_message, _filter_qs, _product_decimal, _profit_expr, _write_export_header,
)

_NAME_MAX = 200
_CATEGORY_NAME_MAX = 120


def _branch_or_404(request):
    branches, branch, _, _ = _common_filters(request)
    if branch is None:
        raise Http404("No branch selected")
    if not add_on_rules.enabled_for(branch):
        raise Http404("Add-ons are switched on at test branches only")
    return branches, branch


def _sync_branch_names(branch):
    """The branches "Sync to all branches" would write to, for the form."""
    return [b.name for b in add_on_rules.sync_targets(branch)]


def _context(request, branches, branch, active, **extra):
    return {
        "active": active,
        "branches": branches,
        "branch": branch,
        "hide_dates": True,
        # False at a branch that is not a test branch: the lists say so
        # instead of offering to add anything.
        "add_ons_enabled": add_on_rules.enabled_for(branch),
        "qs": _filter_qs(request),
        **extra,
    }


def _name(post, field, label, limit, errors, required=True):
    value = (post.get(field) or "").strip()
    if required and not value:
        errors.append(f"{label} is required.")
    if len(value) > limit:
        errors.append(f"{label} is {len(value)} characters — the most that fits is {limit}.")
    return value


def _whole(post, field, label, errors):
    raw = (post.get(field) or "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        errors.append(f"{label} must be a whole number — “{raw}” isn't one.")
        return 0
    if value < 0:
        errors.append(f"{label} can't be below 0.")
        return 0
    return value


# ── Add-ons ─────────────────────────────────────────────────────────────────
def _apply_add_on_form(add_on, post):
    errors = []
    add_on.name = _name(post, "name", "Add-on name", _NAME_MAX, errors)
    add_on.name_th = _name(post, "name_th", "Thai name", _NAME_MAX, errors, required=False)
    add_on.cost = _product_decimal(post, "cost", "Cost", errors)
    add_on.price = _product_decimal(post, "price", "Price", errors)
    if add_on.cost < 0 or add_on.price < 0:
        errors.append("Cost and price can't be below 0.")
    add_on.active = post.get("active") == "on"
    return errors


def _save_add_on(request, add_on, previous_name, verb):
    fanout = None
    with transaction.atomic():
        add_on.save()
        if request.POST.get("sync_all"):
            fanout = add_on_rules.fanout_add_on(add_on, previous_name=previous_name)
    messages.success(request, f"{verb} “{add_on.name}”." + _fanout_message(fanout))


@login_required
def add_on_list(request):
    """The branch's add-ons — SilomPOS's Add-on page: name, cost, price."""
    branches, branch, _, _ = _common_filters(request)
    rows = (
        AddOn.objects.filter(branch=branch)
        .prefetch_related("categories")
        .annotate(n_sold=Count("order_items"))
        .order_by("-active", "name")
    ) if add_on_rules.enabled_for(branch) else AddOn.objects.none()
    return render(request, "backoffice/addon_list.html", _context(
        request, branches, branch, "add_ons", add_ons=rows))


def _add_on_form(request, branches, branch, add_on, mode):
    return render(request, "backoffice/addon_form.html", _context(
        request, branches, branch, "add_ons", add_on=add_on, mode=mode,
        sync_branches=_sync_branch_names(branch)))


@login_required
def add_on_new(request):
    branches, branch = _branch_or_404(request)
    add_on = AddOn(branch=branch, active=True)
    if request.method == "POST":
        errors = _apply_add_on_form(add_on, request.POST)
        if not errors:
            add_on.order = (branch.add_ons.aggregate(m=Max("order"))["m"] or 0) + 1
            _save_add_on(request, add_on, None, "Added")
            return redirect(reverse("backoffice:add_on_list") + f"?{_filter_qs(request)}")
        for e in errors:
            messages.error(request, e)
    return _add_on_form(request, branches, branch, add_on, "new")


@login_required
def add_on_detail(request, add_on_id):
    branches, branch = _branch_or_404(request)
    add_on = get_object_or_404(AddOn, id=add_on_id, branch=branch)
    if request.method == "POST":
        previous_name = add_on.name
        errors = _apply_add_on_form(add_on, request.POST)
        if not errors:
            _save_add_on(request, add_on, previous_name, "Saved")
            return redirect(reverse("backoffice:add_on_list") + f"?{_filter_qs(request)}")
        for e in errors:
            messages.error(request, e)
    return _add_on_form(request, branches, branch, add_on, "edit")


@login_required
def add_on_delete(request, add_on_id):
    """Delete an add-on that has never sold.  One that has is switched off
    instead: past bills keep its name either way (OrderItem snapshots it), but
    the row is what the add-on reports will read."""
    _, branch = _branch_or_404(request)
    add_on = get_object_or_404(AddOn, id=add_on_id, branch=branch)
    if request.method == "POST":
        if add_on.order_items.exists():
            add_on.active = False
            add_on.save(update_fields=["active", "updated_at"])
            messages.success(request, f"“{add_on.name}” has been sold, so it is switched off "
                                      "instead of deleted. It no longer shows on the till.")
        else:
            name = add_on.name
            add_on.delete()
            messages.success(request, f"Deleted “{name}”.")
    return redirect(reverse("backoffice:add_on_list") + f"?{_filter_qs(request)}")


# ── Add-on categories ───────────────────────────────────────────────────────
def _branch_products(branch):
    return (Product.objects.filter(branch=branch, active=True)
            .select_related("category")
            .order_by("category__order", "category__name", "sort_order", "name"))


def _uuid_or_none(raw):
    try:
        return uuid.UUID(raw or "")
    except ValueError:
        return None


def _from_product(request, branch):
    """The product page a category edit was opened from (``?from_product=``),
    so saving, deleting or cancelling goes back there — this branch's
    products only, anything else is ignored."""
    pid = _uuid_or_none(request.GET.get("from_product"))
    return Product.objects.filter(branch=branch, id=pid).first() if pid else None


def _list_qs(request, from_product=None):
    """The query string a category page keeps: the branch, plus the list's
    search and product filter, or the product page to go back to."""
    if from_product is not None:
        return _filter_qs(request, from_product=str(from_product.id))
    return _filter_qs(request, q=request.GET.get("q") or None,
                      product=request.GET.get("product") or None)


def _back_url(request, branch, from_product=None):
    if from_product is not None:
        return (reverse("backoffice:product_detail", args=[from_product.id])
                + f"?{_filter_qs(request)}#addon")
    return reverse("backoffice:add_on_category_list") + f"?{_list_qs(request)}"


_NEW_OPTIONS_MAX = 50


def _apply_options(post, branch, errors):
    """The category's options table: ``(add_ons, dirty, rows)``.

    ``add_ons`` posts the ids kept in the category (this branch's only).  A
    row that also posts ``opt_name_<id>`` edits that add-on in place — name,
    Thai name, price, on the till; ``new_name`` / ``new_name_th`` /
    ``new_price`` are rows typed in, created as new add-ons on save.
    ``dirty`` is what needs saving, ``rows`` redraws the table as typed when
    the form comes back with an error.  Nothing is saved here."""
    kept = {a.pk: a for a in AddOn.objects.filter(branch=branch, id__in=_ids(post, "add_ons"))}
    add_ons, dirty, rows = [], [], []
    for pk in _ids(post, "add_ons"):
        a = kept.pop(pk, None)
        if a is None:
            continue  # another branch's, or posted twice
        if f"opt_name_{pk}" in post:
            label = f"“{a.name}”"
            before = (a.name, a.name_th, a.price, a.active)
            a.name = _name(post, f"opt_name_{pk}", f"Option name ({label})", _NAME_MAX, errors)
            a.name_th = _name(post, f"opt_name_th_{pk}", f"Thai name ({label})", _NAME_MAX,
                              errors, required=False)
            a.price = _product_decimal(post, f"opt_price_{pk}", f"Price of {label}", errors)
            if a.price < 0:
                errors.append(f"Price of {label} can't be below 0.")
            a.active = post.get(f"opt_active_{pk}") == "on"
            if (a.name, a.name_th, a.price, a.active) != before:
                dirty.append(a)
        add_ons.append(a)
        rows.append({"add_on": a, "new": False})
    names, names_th, prices = (post.getlist("new_name"), post.getlist("new_name_th"),
                               post.getlist("new_price"))
    typed = [i for i, n in enumerate(names) if n.strip() or (i < len(prices) and prices[i].strip())]
    if len(typed) > _NEW_OPTIONS_MAX:
        errors.append(f"At most {_NEW_OPTIONS_MAX} new options at a time.")
        typed = typed[:_NEW_OPTIONS_MAX]
    for i in typed:
        row = {"name": names[i], "name_th": names_th[i] if i < len(names_th) else "",
               "price": prices[i] if i < len(prices) else ""}
        a = AddOn(branch=branch, active=True)
        a.name = _name(row, "name", "New option name", _NAME_MAX, errors)
        a.name_th = _name(row, "name_th", "Thai name of a new option", _NAME_MAX, errors,
                          required=False)
        a.price = _product_decimal(row, "price", f"Price of new option “{a.name}”", errors)
        if a.price < 0:
            errors.append(f"Price of new option “{a.name}” can't be below 0.")
        add_ons.append(a)
        dirty.append(a)
        rows.append({"add_on": a, "new": True, "typed": row})
    return add_ons, dirty, rows


def _apply_category_form(category, post, branch):
    """Fields onto ``category``; returns ``(errors, add_ons, products, dirty,
    rows)`` — the M2M picks, resolved within ``branch`` only, set after the
    save, and the options to save first (see ``_apply_options``)."""
    errors = []
    category.name = _name(post, "name", "Category name", _CATEGORY_NAME_MAX, errors)
    category.name_th = _name(post, "name_th", "Thai name", _CATEGORY_NAME_MAX, errors,
                             required=False)
    category.min_select = _whole(post, "min_select", "Minimum picks", errors)
    category.max_select = _whole(post, "max_select", "Maximum picks", errors)
    category.order = _whole(post, "order", "Order", errors)
    category.active = post.get("active") == "on"
    if category.max_select and category.min_select > category.max_select:
        errors.append("Minimum picks can't be more than the maximum.")
    # Ids that are not this branch's (a stale tab, a hand-edited POST) are
    # ignored rather than trusted.
    add_ons, dirty, rows = _apply_options(post, branch, errors)
    products = list(Product.objects.filter(branch=branch, id__in=_ids(post, "products")))
    if category.min_select and not add_ons:
        errors.append("A category that needs a pick must offer at least one add-on.")
    return errors, add_ons, products, dirty, rows


def _ids(post, field):
    out = []
    for raw in post.getlist(field):
        try:
            out.append(uuid.UUID(raw))
        except ValueError:
            pass
    return out


def _save_category(request, category, add_ons, products, previous_name, verb, dirty=()):
    fanout = None
    with transaction.atomic():
        for a in dirty:
            if a._state.adding:
                last = category.branch.add_ons.aggregate(m=Max("order"))["m"]
                a.order = (last or 0) + 1
            a.save()
        category.save()
        category.add_ons.set(add_ons)
        category.products.set(products)
        if request.POST.get("sync_all"):
            fanout = add_on_rules.fanout_add_on_category(category, previous_name=previous_name)
    message = f"{verb} “{category.name}”." + _fanout_message(fanout)
    missing = (fanout or {}).get("missing_products") or {}
    if missing:
        message += " Some linked products are not sold at " + ", ".join(
            f"{name} ({n})" for name, n in sorted(missing.items())) + "; skipped there."
    messages.success(request, message)


@login_required
def add_on_category_list(request):
    """The branch's categories.  ``?product=`` narrows to one product's (the
    product page's Manage button); ``?q=`` searches category, add-on and
    product names — the same name ("Size") is often on many products."""
    branches, branch, _, _ = _common_filters(request)
    query = (request.GET.get("q") or "").strip()
    product = None
    rows = AddOnCategory.objects.none()
    if add_on_rules.enabled_for(branch):
        rows = AddOnCategory.objects.filter(branch=branch)
        pid = _uuid_or_none(request.GET.get("product"))
        product = Product.objects.filter(branch=branch, id=pid).first() if pid else None
        if product is not None:
            rows = rows.filter(products=product)
        if query:
            rows = rows.filter(
                Q(name__icontains=query) | Q(name_th__icontains=query)
                | Q(products__name__icontains=query) | Q(add_ons__name__icontains=query))
        rows = (
            AddOnCategory.objects.filter(pk__in=rows.values("pk"))
            .annotate(n_add_ons=Count("add_ons", distinct=True),
                      n_products=Count("products", distinct=True))
            .prefetch_related(
                Prefetch("add_ons", queryset=AddOn.objects.order_by("name")),
                Prefetch("products", queryset=Product.objects.only("id", "name").order_by("name")))
            .order_by("order", "name")
        )
    return render(request, "backoffice/addon_category_list.html", _context(
        request, branches, branch, "add_on_categories", categories=rows,
        q=query, filter_product=product,
        list_qs=_list_qs(request),
        # The search form and "Show all" drop the product filter.
        base_qs=_filter_qs(request)))


def _category_form(request, branches, branch, category, mode, rows=None, products=None,
                   from_product=None):
    if rows is None:
        rows = ([{"add_on": a, "new": False} for a in category.add_ons.order_by("order", "name")]
                if mode == "edit" else [])
        products = list(category.products.all()) if mode == "edit" else []
        if mode == "new" and from_product is not None:
            products = [from_product]  # "new" from a product page starts on it
    # The *other* categories each add-on is in, as "Size · Banana Nutella":
    # editing it here changes it there too, and the imported names alone
    # ("1lb", "1lb", "1lb") don't say which cake's it is.
    cat_label = {}
    for c in (AddOnCategory.objects.filter(branch=branch)
              .prefetch_related(Prefetch("products", queryset=Product.objects.only("id", "name")
                                         .order_by("name")))):
        names = [p.name for p in c.products.all()]
        cat_label[c.pk] = c.name + (" · " + ", ".join(names[:2]) if names else "") + (
            f" +{len(names) - 2}" if len(names) > 2 else "")
    in_cats = defaultdict(list)
    for add_on_id, cat_id in (AddOnCategory.add_ons.through.objects
                              .filter(addon__branch=branch)
                              .values_list("addon_id", "addoncategory_id")):
        if cat_id != category.pk or mode == "new":
            in_cats[add_on_id].append(cat_label.get(cat_id, ""))
    for row in rows:
        row["others"] = [] if row["new"] else sorted(in_cats[row["add_on"].pk])
    picked_products = {p.pk for p in products}
    all_products = list(_branch_products(branch))
    return render(request, "backoffice/addon_category_form.html", _context(
        request, branches, branch, "add_on_categories",
        category=category, mode=mode,
        option_rows=rows,
        picker_add_ons=[
            {"a": a, "others": sorted(in_cats[a.pk])}
            for a in AddOn.objects.filter(branch=branch).order_by("-active", "name")
            if not any(not r["new"] and r["add_on"].pk == a.pk for r in rows)],
        ticked_products=[p for p in all_products if p.pk in picked_products],
        from_product=from_product,
        list_qs=_list_qs(request, from_product),
        back_url=_back_url(request, branch, from_product),
        all_products=all_products,
        picked_products=picked_products,
        sync_branches=_sync_branch_names(branch)))


@login_required
def add_on_category_new(request):
    branches, branch = _branch_or_404(request)
    last = branch.add_on_categories.aggregate(m=Max("order"))["m"]
    category = AddOnCategory(branch=branch, active=True, order=(last or 0) + 1)
    origin = _from_product(request, branch)
    if request.method == "POST":
        errors, add_ons, products, dirty, rows = _apply_category_form(
            category, request.POST, branch)
        if not errors:
            _save_category(request, category, add_ons, products, None, "Added", dirty)
            return redirect(_back_url(request, branch, origin))
        for e in errors:
            messages.error(request, e)
        return _category_form(request, branches, branch, category, "new", rows, products,
                              from_product=origin)
    return _category_form(request, branches, branch, category, "new", from_product=origin)


@login_required
def add_on_category_detail(request, category_id):
    branches, branch = _branch_or_404(request)
    category = get_object_or_404(AddOnCategory, id=category_id, branch=branch)
    origin = _from_product(request, branch)
    if request.method == "POST":
        previous_name = category.name
        errors, add_ons, products, dirty, rows = _apply_category_form(
            category, request.POST, branch)
        if not errors:
            _save_category(request, category, add_ons, products, previous_name, "Saved", dirty)
            return redirect(_back_url(request, branch, origin))
        for e in errors:
            messages.error(request, e)
        return _category_form(request, branches, branch, category, "edit", rows, products,
                              from_product=origin)
    return _category_form(request, branches, branch, category, "edit", from_product=origin)


@login_required
def add_on_category_delete(request, category_id):
    """Delete a category.  Its add-ons and products stay; only the grouping
    and the links go."""
    _, branch = _branch_or_404(request)
    category = get_object_or_404(AddOnCategory, id=category_id, branch=branch)
    if request.method == "POST":
        name = category.name
        category.delete()
        messages.success(request, f"Deleted “{name}”. Its add-ons are still in the list.")
    return redirect(_back_url(request, branch, _from_product(request, branch)))


# ─── Sales by add-on ────────────────────────────────────────────────────
# The "Sales by modifier" report every POS keeps (Loyverse, Square, Lightspeed):
# how often each add-on was picked, what it brought in and what it cost.  An
# add-on is sold as its own line under the product (bravepos.orders), with
# its price and cost as they were at the sale, so the numbers do not move
# when an add-on is edited later.  Same window and cancelled-bill rule as
# Product performance.

def _add_on_sold_lines(branch, dfrom, dto):
    start, end = _date_window(dfrom, dto)
    lines = OrderItem.objects.filter(
        parent__isnull=False,
        order__created_at__gte=start, order__created_at__lte=end,
    ).exclude(order__status="cancel")
    if branch:
        lines = lines.filter(order__branch=branch)
    return lines


def _report_add_on_rows(branch, dfrom, dto):
    """One row per add-on over the window, best seller first.  A line whose
    add-on has since been deleted (or was never known to the server) is
    grouped by the name it was sold under."""
    lines = _add_on_sold_lines(branch, dfrom, dto)
    cost_expr = ExpressionWrapper(
        Coalesce(F("cost"), Decimal(0)) * F("qty"),
        output_field=DecimalField(max_digits=14, decimal_places=2))
    # Annotated as sum_* : "cost" is a field of OrderItem, and an annotation
    # of that name would shadow it inside the profit expression.
    sums = dict(sum_quantity=Sum("qty"), sum_sales=Sum(F("price") * F("qty")),
                sum_cost=Sum(cost_expr), sum_profit=Sum(_profit_expr()),
                sum_bills=Count("order", distinct=True))

    def totals(r):
        return {k[4:]: r[k] or 0 for k in sums}

    known = {r["add_on_id"]: r for r in
             lines.filter(add_on__isnull=False).values("add_on_id").annotate(**sums)}
    gone = list(lines.filter(add_on__isnull=True).values("name").annotate(**sums))

    add_ons = {a.pk: a for a in AddOn.objects.filter(pk__in=known)
               .prefetch_related(Prefetch("categories", queryset=AddOnCategory.objects.order_by("name")))}
    # Which products each add-on went on, most units first.
    sold_on = defaultdict(list)
    for r in (lines.filter(add_on__isnull=False)
              .values("add_on_id", "parent__name").annotate(q=Sum("qty")).order_by("-q")):
        sold_on[r["add_on_id"]].append(r["parent__name"])

    rows = []
    for pk, r in known.items():
        a = add_ons.get(pk)
        rows.append({
            "name": a.name if a else "(deleted add-on)",
            "name_th": a.name_th if a else "",
            "categories": ", ".join(c.name for c in a.categories.all()) if a else "",
            "active": a.active if a else False,
            "sold_on": sold_on.get(pk, []),
            **totals(r),
        })
    for r in gone:
        rows.append({"name": r["name"], "name_th": "", "categories": "", "active": False,
                     "sold_on": [], "deleted": True, **totals(r)})
    rows.sort(key=lambda r: (-r["sales"], -r["quantity"], r["name"]))
    return rows


@login_required
def report_add_on(request):
    branches, branch, dfrom, dto = _common_filters(request)
    rows = _report_add_on_rows(branch, dfrom, dto)

    query = (request.GET.get("q") or "").strip()
    if query:
        needle = query.lower()
        rows = [r for r in rows if needle in r["name"].lower()
                or needle in (r["name_th"] or "").lower()]

    units = sum(r["quantity"] for r in rows)
    revenue = sum((r["sales"] for r in rows), Decimal(0))
    cost = sum((r["cost"] for r in rows), Decimal(0))
    profit = sum((r["profit"] for r in rows), Decimal(0))
    peak = max((r["sales"] for r in rows), default=Decimal(0)) or Decimal(1)
    for i, r in enumerate(rows, start=1):
        r["rank"] = i
        r["share"] = float(r["sales"] / revenue * 100) if revenue else 0
        r["bar"] = float(r["sales"] / peak * 100)
        r["margin"] = float(r["profit"] / r["sales"] * 100) if r["sales"] else 0

    # Bills that carried at least one add-on, out of all bills in the window
    # — how often the cashier (or customer) takes the extra.
    lines = _add_on_sold_lines(branch, dfrom, dto)
    bills_with = lines.values("order_id").distinct().count()
    start, end = _date_window(dfrom, dto)
    all_bills = Order.objects.filter(created_at__gte=start, created_at__lte=end).exclude(status="cancel")
    if branch:
        all_bills = all_bills.filter(branch=branch)
    all_bills = all_bills.count()

    paginator = Paginator(rows, 50)
    page_obj = paginator.get_page(request.GET.get("page"))
    return render(request, "backoffice/report_add_on.html", {
        "active": "report_add_on",
        "branches": branches, "branch": branch,
        "date_from": dfrom.isoformat(), "date_to": dto.isoformat(),
        "rows": page_obj.object_list, "page_obj": page_obj, "paginator": paginator,
        "query": query, "count": len(rows),
        "units": units, "revenue": revenue, "cost": cost, "profit": profit,
        "margin": float(profit / revenue * 100) if revenue else 0,
        "best": rows[0] if rows else None,
        "bills_with": bills_with, "all_bills": all_bills,
        "attach_rate": (bills_with / all_bills * 100) if all_bills else 0,
        "qs": _filter_qs(request, q=query or None),
    })


@login_required
def report_add_on_export(request):
    _branches, branch, dfrom, dto = _common_filters(request)
    rows = _report_add_on_rows(branch, dfrom, dto)
    fname_branch = branch.name.replace(" ", "_") if branch else "all"
    response, writer = _csv_response(
        f"sales_by_add_on_{fname_branch}_{dfrom.isoformat()}_{dto.isoformat()}.csv")
    _write_export_header(writer, "Sales report by Add-on", branch, dfrom, dto)
    writer.writerow(["#", "Add-on", "Thai name", "Categories", "Quantity", "Bills",
                     "Sales", "Cost", "Profit", "Sold on"])
    tot = {k: Decimal(0) for k in ("sales", "cost", "profit")}
    qty = 0
    for i, r in enumerate(rows, start=1):
        writer.writerow([i, r["name"], r["name_th"], r["categories"], r["quantity"], r["bills"],
                         _csv_num(r["sales"]), _csv_num(r["cost"]), _csv_num(r["profit"]),
                         ", ".join(r["sold_on"])])
        qty += r["quantity"]
        for k in tot:
            tot[k] += r[k]
    writer.writerow(["Total", "", "", "", qty, "", _csv_num(tot["sales"]),
                     _csv_num(tot["cost"]), _csv_num(tot["profit"]), ""])
    return response
