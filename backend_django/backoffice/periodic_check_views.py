"""Periodic stock check: count the shop, and on-hand follows the count.

Every active product of the branch is listed with its on-hand quantity and a
box for what is actually on the shelf.  Saving compares each typed count with
on-hand: products that came out higher go on one Stock In document, those
that came out lower on one Stock Out document, both of type
``PERIODIC_CHECK_TYPE`` — so the variance reads in the Stock in / Stock out
reports like any other paperwork.  They are left out of the repeat-stock
alert (signals.record_stock_document_alert).  A box left empty was not
counted and is left alone.

The count is kept in the browser (localStorage) while it is typed, so a
refresh or a closed tab does not lose it; the page clears it once saved.

At a branch with buying units (``dry_ice.enabled_for``) a product that has
any gets a unit picker beside its box: 3 on KG is 12 Piece on the shelf
(``stock_units.to_base``, the server's factor).  Whole KG only — a part-used
bag is counted in the own unit.  The documents filed stay in the own unit.

Counting a shop takes a while and the tills keep selling.  The form posts the
on-hand each line was shown with; if any of those has moved by the time Save
arrives, nothing is saved and the page comes back with the new figures, so
the confirmation the person agreed to is exactly what was filed.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Sum
from django.db.models.functions import Length
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone

from bravepos import dry_ice, stock_units
from bravepos.models import (
    PERIODIC_CHECK_TYPE, PeriodicStockCheck, Product, StockDocumentItem,
)
from bravepos.views import (
    find_duplicate_stock_document, lock_branch_stock_documents,
    save_stock_in_document, save_stock_out_document,
)

from .views import _common_filters, _date_window, _filter_qs

_SAVED_KEY = "periodic_check_saved"


def _products(branch):
    if branch is None:
        return []
    rows = (Product.objects
            .filter(branch=branch, active=True)
            .select_related("category")
            .defer("image_url", "image_base64")
            .annotate(image_len=Length("image_url") + Length("image_base64"))
            .order_by("name"))
    if not dry_ice.enabled_for(branch):
        return list(rows)
    rows = list(rows.select_related("unit").prefetch_related("stock_units__unit"))
    for p in rows:
        # The row's unit picker: [{unit_id, unit, factor}], [] for none.
        p.buy_unit_rows = stock_units.buy_units(p)
    return rows


def _whole(raw):
    """A non-negative whole number from a posted box, or None."""
    try:
        value = Decimal(str(raw).strip())
    except InvalidOperation:
        return None
    if value < 0 or value != value.to_integral_value():
        return None
    return int(value)


def _posted_counts(request, branch):
    """``([(product, seen, counted)], error)`` from the posted triples.

    At a ``dry_ice.enabled_for`` branch a parallel ``unit`` list too ("" =
    the product's own unit); a count in a buying unit comes back in the own
    unit (3 KG → 12)."""
    ids = request.POST.getlist("product_id")
    units = request.POST.getlist("unit") if dry_ice.enabled_for(branch) else []
    if units and len(units) != len(ids):
        return None, "The page was out of date. Reload it and save again."
    units = units or [""] * len(ids)
    rows = Product.objects.filter(branch=branch, active=True, id__in=ids)
    if any(u.strip() for u in units):
        rows = rows.select_related("unit").prefetch_related("stock_units__unit")
    products = {str(p.id): p for p in rows}
    out, seen_ids = [], set()
    for pid, raw_seen, raw_count, unit_id in zip(ids, request.POST.getlist("seen"),
                                                 request.POST.getlist("count"), units):
        p = products.get(pid)
        if p is None or pid in seen_ids:
            continue
        seen_ids.add(pid)
        counted = _whole(raw_count)
        if counted is None:
            return None, f"{p.name}: the count must be a whole number, 0 or more."
        if unit_id.strip():
            try:
                counted = int(stock_units.to_base(p, unit_id, counted, count=True)[0])
            except stock_units.StockUnitError as exc:
                return None, f"{p.name}: {exc}"
        try:
            seen = int(raw_seen)
        except (TypeError, ValueError):
            return None, "The page was out of date. Reload it and save again."
        out.append((p, seen, counted))
    if not out:
        return None, "Type a count for at least one product."
    return out, None


def _save(request, branch):
    """File the count.  Returns ``(saved, error)``; ``saved`` is the summary
    the page shows afterwards."""
    counts, error = _posted_counts(request, branch)
    if error:
        return None, error

    arrived = timezone.now()
    created_by = getattr(request.user, "name", "") or getattr(request.user, "username", "")
    # Lines as the person confirmed them: against the on-hand they were shown.
    ups = [(p, Decimal(c - s), p.cost or Decimal(0), Decimal(0)) for p, s, c in counts if c > s]
    downs = [(p, Decimal(s - c), p.cost or Decimal(0), Decimal(0)) for p, s, c in counts if c < s]
    header = {"reason": PERIODIC_CHECK_TYPE}

    with transaction.atomic():
        lock_branch_stock_documents(branch)
        # A double click posts the form twice; the second copy finds the
        # first one's documents instead of tripping the on-hand check below.
        if ups or downs:
            lines = lambda ls: [(p.id, p.name, q) for p, q, _pr, _d in ls]  # noqa: E731
            dup_in = ups and find_duplicate_stock_document(
                branch, "in", arrived, created_by, header, lines(ups))
            dup_out = downs and find_duplicate_stock_document(
                branch, "out", arrived, created_by, header, lines(downs))
            if (dup_in or not ups) and (dup_out or not downs):
                return _summary(counts, dup_in or None, dup_out or None), None

        locked = {p.pk: p for p in Product.objects.select_for_update()
                  .filter(pk__in=[p.pk for p, _s, _c in counts]).order_by("id")}
        moved = [p.name for p, s, _c in counts if (locked[p.pk].stock or 0) != s]
        if moved:
            names = ", ".join(moved[:5]) + (f" and {len(moved) - 5} more" if len(moved) > 5 else "")
            return None, (f"On hand changed for {names} while you were counting — a sale or a "
                          f"stock document since the page opened. Nothing was saved. On hand now "
                          f"shows the latest figures and your counts are kept: check the "
                          f"differences and save again.")

        doc_in = save_stock_in_document(
            branch, ups, reason=PERIODIC_CHECK_TYPE, created_by=created_by) if ups else None
        doc_out = save_stock_out_document(
            branch, downs, PERIODIC_CHECK_TYPE, created_by=created_by) if downs else None
        # Recorded even when every count matched: it is what the overdue
        # alert (periodic_check_alerts) looks for.
        PeriodicStockCheck.objects.create(
            branch=branch, created_by=created_by, counted=len(counts),
            stock_in=doc_in, stock_out=doc_out)
    return _summary(counts, doc_in, doc_out), None


def _summary(counts, doc_in, doc_out):
    def doc(d, name):
        return {"no": d.document_no, "url": reverse(f"backoffice:{name}", args=[d.id])} if d else None
    return {
        "counted": len(counts),
        "up": sum(1 for _p, s, c in counts if c > s),
        "down": sum(1 for _p, s, c in counts if c < s),
        "same": sum(1 for _p, s, c in counts if c == s),
        "doc_in": doc(doc_in, "stock_in_document"),
        "doc_out": doc(doc_out, "stock_out_document"),
    }


@login_required
def periodic_check(request):
    branches, branch, _dfrom, _dto = _common_filters(request)
    error = None
    if request.method == "POST" and branch is not None:
        saved, error = _save(request, branch)
        if error is None:
            # One-shot, so the page clears the browser's draft once — not on
            # every later visit to the same address.
            request.session[_SAVED_KEY] = saved
            return redirect(reverse("backoffice:periodic_check") + f"?branch={branch.id}")
    products = _products(branch)
    categories = sorted({p.category.id: p.category for p in products if p.category_id}.values(),
                        key=lambda c: c.name.casefold())
    return render(request, "backoffice/periodic_check.html", {
        "active": "periodic_check",
        "branches": branches,
        "branch": branch,
        "products": products,
        "categories": categories,
        "uncategorised": any(not p.category_id for p in products),
        "buy_units_on": dry_ice.enabled_for(branch),
        "saved": request.session.pop(_SAVED_KEY, None) if request.method == "GET" else None,
        "error": error,
        "hide_dates": True,
    })


@login_required
def periodic_checks(request):
    """Inventory reports → Periodic stock check: every saved count of the
    branch in the date range, with the Stock In / Stock Out it filed."""
    branches, branch, dfrom, dto = _common_filters(request)
    start, end = _date_window(dfrom, dto)
    checks = (PeriodicStockCheck.objects
              .filter(branch=branch, created_at__gte=start, created_at__lte=end)
              .select_related("stock_in", "stock_out")
              .order_by("-created_at"))
    page_obj = Paginator(checks, 50).get_page(request.GET.get("page"))
    rows = list(page_obj.object_list)
    docs = [d for r in rows for d in (r.stock_in, r.stock_out) if d is not None]
    sums = {s["document"]: s for s in StockDocumentItem.objects
            .filter(document__in=docs).values("document")
            .annotate(lines=Count("id"), qty=Sum("qty"))}
    for r in rows:
        for d in (r.stock_in, r.stock_out):
            if d is not None:
                s = sums.get(d.pk, {})
                d.line_count, d.qty_sum = s.get("lines", 0), s.get("qty") or 0
    return render(request, "backoffice/periodic_check_list.html", {
        "active": "periodic_checks",
        "branches": branches,
        "branch": branch,
        "date_from": dfrom.isoformat(),
        "date_to": dto.isoformat(),
        "rows": rows,
        "page_obj": page_obj,
        "paginator": page_obj.paginator,
        "qs": _filter_qs(request),
    })
