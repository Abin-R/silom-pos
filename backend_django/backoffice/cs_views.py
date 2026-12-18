"""JSON endpoints behind the backoffice's take-order page (CS orders).

Every rule lives in ``bravepos.cs_orders``; these only parse, call and answer.
A refusal is ``400 {"errors": [...]}`` worded for CS.  Signed-in backoffice
users only; the limited roles (viewer, packer, …) are kept out by
``ViewerAccessMiddleware`` like every other page they are not listed for.
"""
from __future__ import annotations

import datetime
import json
import logging
import uuid
from decimal import Decimal
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db.models import Case, Count, F, Q, When
from django.http import Http404, HttpResponse, JsonResponse
from django.conf import settings
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST

from bravepos import cs_orders, images
from bravepos.gateways import get_shop_settings

logger = logging.getLogger(__name__)
from bravepos.cs_orders import CsOrderError
from backoffice.middleware import may_open
from bravepos.models import CsOrder, CsSlip, Driver


def _refused(errors, status=400):
    errors = errors.errors if isinstance(errors, CsOrderError) else errors
    return JsonResponse({"errors": list(errors)}, status=status)


def _body(request):
    try:
        data = json.loads(request.body.decode("utf-8") or "{}")
    except ValueError:
        raise CsOrderError("The request was not JSON.")
    if not isinstance(data, dict):
        raise CsOrderError("The request was not a JSON object.")
    if data.get("delivery_at"):
        when = parse_datetime(str(data["delivery_at"]))
        if when is None:
            raise CsOrderError("The delivery date and time could not be read.")
        data["delivery_at"] = timezone.make_aware(when) if timezone.is_naive(when) else when
    elif "delivery_at" in data:
        data["delivery_at"] = None
    for key in ("pickup_branch_id", "driver_id"):
        if key in data and not data[key]:
            data[key] = None
    return data


def _money(value):
    return str(Decimal(value).quantize(Decimal("0.01")))


def order_json(cs):
    order = cs.order
    return {
        "id": str(cs.id), "reference": cs.reference, "status": cs.status,
        "status_label": cs.get_status_display(),
        "sale_number": order.order_number if order else "", "sale_history": cs.sale_history,
        "customer_name": cs.customer_name, "phone": cs.phone,
        "customer_id": str(cs.customer_id) if cs.customer_id else None,
        "source": cs.source, "source_name": cs.source_name, "chat_url": cs.chat_url, "tags": cs.tags,
        "items": cs.items,
        "is_delivery": cs.is_delivery,
        "pickup_branch_id": str(cs.pickup_branch_id) if cs.pickup_branch_id else None,
        "delivery_at": timezone.localtime(cs.delivery_at).isoformat() if cs.delivery_at else None,
        "address": cs.address, "address_info": cs.address_info,
        "lat": str(cs.lat) if cs.lat is not None else None,
        "lng": str(cs.lng) if cs.lng is not None else None,
        "recipient_name": cs.recipient_name, "recipient_phone": cs.recipient_phone,
        "vehicle": cs.vehicle,
        "delivery_quote": _money(cs.delivery_quote) if cs.delivery_quote is not None else None,
        "delivery_fee": _money(cs.delivery_fee),
        "driver_id": str(cs.driver_id) if cs.driver_id else None,
        "driver_name": cs.driver.name if cs.driver_id else "",
        "extra_discount": _money(cs.extra_discount), "extra_discount_reason": cs.extra_discount_reason,
        "extra_charge": _money(cs.extra_charge), "extra_charge_reason": cs.extra_charge_reason,
        "crm_reward": cs.crm_reward, "reward_discount": _money(cs.reward_discount),
        "goods_total": _money(cs.goods_total), "total": _money(cs.total),
        "paid_amount": _money(cs.paid_amount), "outstanding": _money(cs.outstanding),
        "payment_method": cs.payment_method, "beam_links": cs.beam_links,
        "slips": [{"id": str(s.id), "url": f"/backoffice/cs/api/orders/{cs.id}/slips/{s.id}.jpg",
                   "by": s.uploaded_by_name} for s in cs.slips.all() if s.kind == "payment"] if cs.pk else [],
        # Photos for the kitchen; one carried over from Shopster is its own link.
        "references": [{"id": str(s.id), "url": s.url or f"/backoffice/cs/api/orders/{cs.id}/slips/{s.id}.jpg",
                        "by": s.uploaded_by_name} for s in cs.slips.all() if s.kind == "reference"]
        if cs.pk else [],
        "customer_note": cs.customer_note, "internal_note": cs.internal_note,
        "tax_invoice": cs.tax_invoice,
        "needs_reprint": cs.needs_reprint,
        "shopster_order_id": cs.shopster_order_id,
        "sale_elsewhere": cs_orders.sale_elsewhere(cs),
        "printed_at": timezone.localtime(cs.printed_at).isoformat() if cs.printed_at else None,
        "placing_errors": cs_orders.placing_errors(cs) if cs.status == "draft" else [],
        "summary": {"th": cs_orders.summary(cs, "th"), "en": cs_orders.summary(cs, "en")},
        "created_by": cs.created_by_name, "updated_by": cs.updated_by_name,
        # "12 Dec 14:05", for the header line; placed only when it differs
        # (an imported order's two are the same Shopster time).
        "ordered_label": _when(cs.ordered_at) if cs.pk else "",
        "placed_label": (_when(cs.placed_at)
                         if cs.placed_at and not cs.shopster_order_id else ""),
    }


def _when(dt):
    if dt is None:
        return ""
    local = timezone.localtime(dt)
    return f"{local.day} {local:%b %H:%M}" + ("" if local.year == timezone.localdate().year
                                              else f" {local.year}")


def _order(order_id):
    return get_object_or_404(CsOrder.objects.select_related("order", "pickup_branch"), pk=order_id)


@login_required
@require_GET
def customer_lookup(request):
    try:
        return JsonResponse(cs_orders.lookup_customer(request.GET.get("phone", "")))
    except CsOrderError as exc:
        return _refused(exc)


@login_required
@require_POST
def delivery_quote(request):
    try:
        data = _body(request)
        result = cs_orders.delivery_quote(data.get("lat"), data.get("lng"), data.get("vehicle", "bike"))
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse({"quote": _money(result["quote"]) if result["quote"] is not None else None,
                         "fee": _money(result["fee"])})


@login_required
@require_POST
def order_create(request):
    try:
        cs = cs_orders.save_draft(_body(request), request.user)
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse(order_json(cs), status=201)


@login_required
def order_detail(request, order_id):
    """GET: the order, after asking Beam about any open link.  POST: save it —
    a draft is saved as it is; a placed order is edited (sale re-rung)."""
    cs = _order(order_id)
    if request.method == "GET":
        if any(l.get("status") == "active" for l in cs.beam_links or []):
            try:
                cs = cs_orders.sync_beam_links(cs, request.user)
            except CsOrderError:
                logger.exception("CS %s: Beam check failed on open", cs.reference)
                cs = _order(order_id)
        return JsonResponse(order_json(cs))
    if request.method != "POST":
        return HttpResponse(status=405)
    try:
        data = _body(request)
        if cs.status == "draft":
            cs = cs_orders.save_draft(data, request.user, cs=cs)
        else:
            cs = cs_orders.edit_placed(cs, data, request.user)
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse(order_json(cs))


def _action(fn):
    @login_required
    @require_POST
    def view(request, order_id):
        try:
            cs = fn(_order(order_id), request.user)
        except CsOrderError as exc:
            return _refused(exc)
        return JsonResponse(order_json(CsOrder.objects.get(pk=cs.pk)))
    return view


order_place = _action(cs_orders.place)
order_cancel = _action(cs_orders.cancel)
order_fulfil = _action(cs_orders.fulfil)
order_reprint = _action(cs_orders.request_reprint)


@login_required
@require_GET
def order_tax_invoice(request, order_id):
    """The order's A4 tax invoice as a PDF (bravepos.tax_invoice), to send the
    customer.  It bills the order's sale, so it exists once the order is placed."""
    from bravepos import tax_invoice
    cs = _order(order_id)
    if cs_orders.sale_elsewhere(cs):
        return HttpResponse(f"{cs.reference} was paid and invoiced in Shopster before the switch; "
                            f"its tax invoice comes from there.", status=400, content_type="text/plain")
    try:
        data = tax_invoice.invoice_data(cs)
    except tax_invoice.NoInvoice as exc:
        return HttpResponse(str(exc), status=400, content_type="text/plain; charset=utf-8")
    response = HttpResponse(tax_invoice.render(data), content_type="application/pdf")
    # Downloaded, never shown in a tab, and never kept by the browser: a tab
    # left open showed a buyer's old details after they were corrected
    # (CS000243, 2026-12-17).  Each press draws the invoice from today's data.
    response["Content-Disposition"] = f'attachment; filename="tax-invoice-{data["invoice"]["number"]}.pdf"'
    response["Cache-Control"] = "no-store"
    return response


@login_required
@require_POST
def order_beam_link(request, order_id):
    cs = _order(order_id)
    try:
        link = cs_orders.create_beam_link(cs, request.user)
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse({"link": link, "order": order_json(CsOrder.objects.get(pk=cs.pk))})


@login_required
@require_POST
def order_slip_upload(request, order_id):
    """A transfer slip (``kind=payment``, the default) or reference photos for
    the kitchen (``kind=reference``, several at once)."""
    cs = _order(order_id)
    kind = request.POST.get("kind") or "payment"
    uploads = request.FILES.getlist("slip")
    if not uploads:
        return _refused(["Choose a photo."])
    try:
        for upload in uploads if kind == "reference" else uploads[:1]:
            try:
                cs_orders.add_slip(cs, upload, request.user, kind=kind)
            except images.InvalidImage:
                return _refused([f"{upload.name} is not an image."])
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse(order_json(_order(order_id)))


@login_required
@require_POST
def order_reference_remove(request, order_id, slip_id):
    cs = _order(order_id)
    try:
        cs_orders.remove_reference(cs, slip_id)
    except CsOrderError as exc:
        return _refused(exc)
    return JsonResponse(order_json(_order(order_id)))


@login_required
@require_GET
def order_logistics_summary(request, order_id):
    """The order as Shopster's Google Calendar event showed it, for the
    orders list's "View summary" (cs_orders.logistics_summary)."""
    cs = get_object_or_404(CsOrder.objects.select_related("order", "pickup_branch", "driver"), pk=order_id)
    return JsonResponse(cs_orders.logistics_summary(cs, order_link=may_open(request.user, "cs_take_order")))


@login_required
@require_GET
def order_slip_image(request, order_id, slip_id):
    slip = CsSlip.objects.filter(pk=slip_id, cs_order_id=order_id).first()
    if slip is None:
        raise Http404
    # Logistics and packers open reference photos from View summary; transfer
    # slips (proof of payment) stay with whoever can open the order.
    if slip.kind != "reference" and not may_open(request.user, "cs_take_order"):
        raise Http404
    if slip.url:
        return redirect(slip.url)
    response = HttpResponse(bytes(slip.data), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=3600"
    return response


def _product_image(product):
    """The product's photo: a hosted URL as it is, or a photo stored in the
    row (a data URI) through the backoffice's own image endpoint, cached by
    content hash — the same way the catalogue shows them."""
    raw = product.image_url or product.image_base64 or ""
    if raw.startswith("http"):
        return raw
    if images.is_data_uri(raw):
        return reverse("backoffice:product_image", args=[product.id]) + "?v=" + images.digest(raw)
    return ""


@login_required
@require_GET
def options(request):
    """What the page's pickers offer: sources, tags, payment methods, drivers,
    pickup branches, and the CS branch's products and add-ons."""
    from bravepos.models import AddOnCategory, Branch, Product
    try:
        branch = cs_orders.cs_branch()
    except CsOrderError as exc:
        return _refused(exc)
    products = (Product.objects.filter(branch=branch, active=True)
                .select_related("category").order_by("category__order", "sort_order", "name"))
    categories = (AddOnCategory.objects.filter(branch=branch, active=True)
                  .prefetch_related("add_ons", "products").order_by("order", "name"))
    shop = get_shop_settings()
    return JsonResponse({
        # For the page's live totals; the server's price() uses the same two.
        "tax_percent": str(shop.tax_percent or 0),
        "card_fee_percent": str(shop.beam_card_fee_percent or 0),
        # Tags that set the source / mean cash, and the Staff Only discounts
        # (cs_orders.TAG_SOURCES / CASH_TAGS / STAFF_DISCOUNTS).
        "tag_sources": [list(pair) for pair in cs_orders.TAG_SOURCES],
        "cash_tags": sorted(cs_orders.CASH_TAGS),
        "cash_sources": sorted(cs_orders.CASH_SOURCES),
        "staff_discounts": [{"label": l, "percent": p} for l, p in cs_orders.STAFF_DISCOUNTS],
        "branch": {"id": str(branch.id), "name": branch.name},
        "sources": [{"code": c, "label": l, "needs_chat_link": n} for c, (l, n) in cs_orders.SOURCES.items()],
        "tags": [{"code": c, "label": l} for c, l in cs_orders.TAGS.items()],
        "payment_methods": [{"code": c, "label": l} for c, l in CsOrder.PAYMENT_CHOICES],
        "drivers": [{"id": str(d.id), "name": d.name} for d in Driver.objects.filter(active=True)],
        "pickup_branches": [{"id": str(b.id), "name": b.name}
                            for b in Branch.objects.filter(active=True, is_cs=False).order_by("name")],
        "products": [{"id": str(p.id), "name": p.name, "name_th": p.name_th, "price": str(p.price),
                      "category": p.category.name if p.category_id else "",
                      "image": _product_image(p)}
                     for p in products],
        "add_on_categories": [{
            "id": str(c.id), "name": c.name, "min": c.min_select, "max": c.max_select,
            "add_ons": [{"id": str(a.id), "name": a.name, "price": str(a.price)}
                        for a in c.add_ons.all() if a.active],
            "product_ids": [str(p.id) for p in c.products.all()],
        } for c in categories],
    })


@login_required
@require_GET
def take_order_page(request, order_id=None):
    """The take-order page.  Everything on it talks to the JSON API above."""
    if order_id is not None:
        _order(order_id)  # a wrong id is a 404 here, not a blank page
    return render(request, "backoffice/cs_take_order.html", {
        "active": "cs_take_order",
        # No branch picker or date range: this page is the CS branch's, today.
        "hide_branch": True, "hide_dates": True,
        "order_id": str(order_id) if order_id else "",
        # The time field's list: whole hours, 24 h.  Other times are typed.
        "hours": [f"{h:02d}:00" for h in range(24)],
        "maps_key": getattr(settings, "GOOGLE_MAPS_BROWSER_KEY", ""),
        "temp_controlled_fee": CsOrder.TEMP_CONTROLLED_FEE,
    })


# ── Orders list and drivers (server-rendered pages) ─────────────────────────
LIST_STATUSES = (
    ("open", "Open", ("draft", "placed")),
    ("draft", "Draft", ("draft",)),
    ("placed", "Placed", ("placed",)),
    ("fulfilled", "Fulfilled", ("fulfilled",)),
    ("cancelled", "Cancelled", ("cancelled",)),
    ("all", "All", None),
)
LIST_PAGE_SIZE = 100
LIST_DEFAULT_DAYS = 7


def _date_param(value, default):
    try:
        return datetime.date.fromisoformat(value) if value else default
    except ValueError:
        return default


def _items_line(items):
    return ", ".join(f"{it.get('qty', 1)}× {it.get('name', '')}" for it in items or [])


@login_required
@require_GET
def orders_page(request):
    """Every CS order by when it goes out, soonest first.  A search looks
    across all dates.  Status changes happen on the order itself; the only
    thing done to several at once is giving them a driver."""
    today = timezone.localdate()
    dfrom, dto, _kind, _driver = _list_params(request.GET)
    query = (request.GET.get("q") or "").strip()
    status = request.GET.get("status") or "open"
    if status not in {key for key, _, _ in LIST_STATUSES}:
        status = "open"
    kind = request.GET.get("kind") or ""
    driver_param = request.GET.get("driver") or ""
    extra = _more_filters(request.GET)
    ordered = _ordered_params(request.GET)

    qs = CsOrder.objects.select_related("order", "pickup_branch", "driver")
    qs = _filter_list(qs, dfrom, dto, kind, driver_param, query, ordered=ordered, **extra)
    counts = qs.aggregate(**{key: Count("id", filter=Q(status__in=wanted)) if wanted else Count("id")
                             for key, _, wanted in LIST_STATUSES})
    wanted = dict((key, w) for key, _, w in LIST_STATUSES)[status]
    if wanted:
        qs = qs.filter(status__in=wanted)
    qs = qs.order_by(F("delivery_at").asc(nulls_first=True), "reference")
    return _render_list(request, qs, counts, dfrom, dto, today, query, status, kind, driver_param,
                        ordered=ordered, **extra)


# Packers and logistics keep the orders page open in place of the old Google
# Calendar: it reloads itself every two minutes (owner, 2026-12-15/16).
AUTO_REFRESH_SECONDS = 120
AUTO_REFRESH_ROLES = {"packer", "logistic"}


DELIVERY_STATUS_FILTERS = [("none", "Not set")] + CsOrder.DELIVERY_STATUS_CHOICES


def _more_filters(params):
    """The Bike/Car, order-source, not-this-driver and delivery-status
    filters, only ever a known value (else none)."""
    vehicle = params.get("vehicle") or ""
    source = params.get("source") or ""
    xdriver = params.get("xdriver") or ""
    dstatus = params.get("dstatus") or ""
    return {"vehicle": vehicle if vehicle in dict(CsOrder.VEHICLE_CHOICES) else "",
            "source": source if source in cs_orders.SOURCES else "",
            "xdriver": xdriver if _is_uuid(xdriver) else "",
            "dstatus": dstatus if dstatus in dict(DELIVERY_STATUS_FILTERS) else ""}


def _ordered_params(params):
    """The "ordered between" dates (``ofrom`` / ``oto``), or None when not
    set.  One end alone means that one day."""
    ofrom = _date_param(params.get("ofrom"), None)
    oto = _date_param(params.get("oto"), None)
    if ofrom is None and oto is None:
        return None
    ofrom, oto = ofrom or oto, oto or ofrom
    return (oto, ofrom) if oto < ofrom else (ofrom, oto)


def _ordered_at_expr():
    """CsOrder.ordered_at in SQL: Shopster's time for an import, else when
    the order was saved here."""
    return Case(When(shopster_order_id__isnull=False, placed_at__isnull=False, then=F("placed_at")),
                default=F("created_at"))


def _day_bounds(dfrom, dto):
    start = timezone.make_aware(datetime.datetime.combine(dfrom, datetime.time.min))
    end = timezone.make_aware(datetime.datetime.combine(dto + datetime.timedelta(days=1), datetime.time.min))
    return start, end


def _filter_list(qs, dfrom, dto, kind, driver_param, query="", vehicle="", source="", xdriver="", dstatus="",
                 ordered=None):
    """The orders list's filters: a search across every date, else the dates;
    then delivery/pickup, the driver, the vehicle (a delivery's) and the
    order source (owner, 2026-12-15); every order but one driver's, and the
    delivery status (a delivery's; owner, 2026-12-15)."""
    if query:
        # Phones are stored as +66…: "0812345678" is found as "812345678".
        digits = "".join(ch for ch in query if ch.isdigit()).lstrip("0")
        match = (Q(reference__icontains=query) | Q(customer_name__icontains=query)
                 | Q(recipient_name__icontains=query) | Q(address__icontains=query)
                 | Q(order__order_number__icontains=query))
        if len(digits) >= 4:
            match |= Q(phone__contains=digits) | Q(recipient_phone__contains=digits)
        qs = qs.filter(match)
    elif ordered:
        # When it was ordered, whatever its delivery date: the delivery dates
        # step aside, as they do for a search.
        start, end = _day_bounds(*ordered)
        qs = qs.annotate(ordered_on=_ordered_at_expr()).filter(ordered_on__gte=start, ordered_on__lt=end)
    else:
        start = timezone.make_aware(datetime.datetime.combine(dfrom, datetime.time.min))
        end = timezone.make_aware(datetime.datetime.combine(dto + datetime.timedelta(days=1), datetime.time.min))
        # A draft with no time yet is still work to do, so it shows at the top.
        qs = qs.filter(Q(delivery_at__gte=start, delivery_at__lt=end)
                       | Q(delivery_at__isnull=True, status="draft"))
    if kind == "delivery":
        qs = qs.filter(is_delivery=True)
    elif kind == "pickup":
        qs = qs.filter(is_delivery=False)
    if driver_param == "none":
        qs = qs.filter(is_delivery=True, driver__isnull=True)
    elif driver_param:
        qs = qs.filter(driver_id=driver_param) if _is_uuid(driver_param) else qs.none()
    if vehicle:
        qs = qs.filter(is_delivery=True, vehicle=vehicle)
    if source:
        qs = qs.filter(source=source)
    if xdriver:
        # The opposite of the driver filter: pickups and deliveries with no
        # driver yet stay in.
        qs = qs.exclude(driver_id=xdriver)
    if dstatus == "none":
        qs = qs.filter(is_delivery=True, delivery_status="")
    elif dstatus:
        qs = qs.filter(is_delivery=True, delivery_status=dstatus)
    return qs


def _list_params(params):
    today = timezone.localdate()
    dfrom = _date_param(params.get("from"), today)
    dto = _date_param(params.get("to"), today + datetime.timedelta(days=LIST_DEFAULT_DAYS - 1))
    if dto < dfrom:
        dfrom, dto = dto, dfrom
    return dfrom, dto, params.get("kind") or "", params.get("driver") or ""


@login_required
@require_POST
def orders_export_sheet(request):
    """The logistics sheet: what the list shows (dates, delivery/pickup,
    driver), placed and fulfilled orders only as the calendar had them, as a
    new tab of the logistics spreadsheet (bravepos.logistics_sheet).  Opened
    in its own browser tab, which goes straight to the new sheet."""
    from bravepos import logistics_sheet
    dfrom, dto, kind, driver_param = _list_params(request.POST)
    extra = _more_filters(request.POST)
    ordered = _ordered_params(request.POST)
    qs = _filter_list(CsOrder.objects.select_related("order", "pickup_branch", "driver"),
                      dfrom, dto, kind, driver_param, "", ordered=ordered, **extra)
    qs = qs.filter(status__in=("placed", "fulfilled"), delivery_at__isnull=False).order_by("delivery_at", "reference")
    orders = list(qs)
    if ordered:
        # The delivery dates stepped aside: the sheet's period is the
        # delivery days of what it holds, and its filter text names the
        # ordered dates.
        days = [timezone.localtime(cs.delivery_at).date() for cs in orders]
        dfrom, dto = (min(days), max(days)) if days else ordered
    label = ""
    if driver_param == "none":
        label = "No driver"
    elif driver_param and _is_uuid(driver_param):
        label = getattr(Driver.objects.filter(pk=driver_param).first(), "name", "")
    # FILTERED TEXT names every filter in use, as the add-on named its text filter.
    if extra["xdriver"]:
        name = getattr(Driver.objects.filter(pk=extra["xdriver"]).first(), "name", "")
        label = " · ".join(x for x in (label, f"Not {name}" if name else "") if x)
    dstatus = dict(DELIVERY_STATUS_FILTERS).get(extra["dstatus"], "")
    ordered_text = ""
    if ordered:
        ordered_text = f"Ordered {ordered[0]:%d/%m/%Y}" + (
            "" if ordered[1] == ordered[0] else f" to {ordered[1]:%d/%m/%Y}")
    label = " · ".join(x for x in (label, ordered_text, dict(CsOrder.VEHICLE_CHOICES).get(extra["vehicle"], ""),
                                   cs_orders.SOURCES.get(extra["source"], ("",))[0],
                                   f"Delivery status: {dstatus}" if dstatus else "") if x)
    try:
        url, _name, _count = logistics_sheet.export(orders, dfrom, dto, label)
    except logistics_sheet.SheetError as exc:
        return HttpResponse(f"<p style='font:16px sans-serif;padding:24px'>The sheet was not made: {escape(str(exc))}</p>",
                            status=502)
    return redirect(url)


def _render_list(request, qs, counts, dfrom, dto, today, query, status, kind, driver_param,
                 vehicle="", source="", xdriver="", dstatus="", ordered=None):
    page_obj = Paginator(qs, LIST_PAGE_SIZE).get_page(request.GET.get("page"))
    rows = [{"cs": cs, "items_line": _items_line(cs.items),
             "day": timezone.localtime(cs.delivery_at).date() if cs.delivery_at else None,
             "source_label": cs_orders.SOURCES.get(cs.source, (cs.source,))[0]}
            for cs in page_obj]
    keep = {k: v for k, v in {"q": query, "status": status, "kind": kind, "driver": driver_param,
                              "vehicle": vehicle, "source": source, "xdriver": xdriver, "dstatus": dstatus,
                              "from": request.GET.get("from"), "to": request.GET.get("to"),
                              "ofrom": ordered[0].isoformat() if ordered else None,
                              "oto": ordered[1].isoformat() if ordered else None}.items() if v}
    return render(request, "backoffice/cs_orders.html", {
        "active": "cs_orders", "hide_branch": True, "hide_dates": bool(query or ordered),
        "ordered_from": ordered[0] if ordered else None, "ordered_to": ordered[1] if ordered else None,
        "date_from": dfrom.isoformat(), "date_to": dto.isoformat(), "today": today,
        "query": query, "status": status, "kind": kind, "driver_param": driver_param,
        "vehicle": vehicle, "source_param": source, "xdriver": xdriver, "dstatus": dstatus,
        "delivery_status_filters": DELIVERY_STATUS_FILTERS,
        "delivery_statuses": CsOrder.DELIVERY_STATUS_CHOICES,
        "sources": [(code, label) for code, (label, _chat) in cs_orders.SOURCES.items()],
        "statuses": [(key, label, counts[key]) for key, label, _ in LIST_STATUSES],
        "rows": rows, "page_obj": page_obj, "paginator": page_obj.paginator,
        # Only the links and buttons this account may use (backoffice.middleware).
        "can_take_order": may_open(request.user, "cs_take_order"),
        "can_assign": may_open(request.user, "cs_orders_assign_driver", write=True),
        "can_export": may_open(request.user, "cs_orders_export_sheet", write=True),
        "can_drivers": may_open(request.user, "cs_drivers"),
        "can_set_delivery_status": may_open(request.user, "cs_order_delivery_status", write=True),
        "can_reprint": may_open(request.user, "cs_order_reprint_slip", write=True),
        # Packers keep this page open instead of the old Google Calendar, so it
        # refreshes itself every minute for them (owner, 2026-12-15).
        "auto_refresh_seconds": AUTO_REFRESH_SECONDS if getattr(request.user, "role", "") in AUTO_REFRESH_ROLES else 0,
        "qs": urlencode(keep), "back": request.get_full_path(),
        "drivers": Driver.objects.filter(active=True),
        "all_drivers": Driver.objects.all(),
    })


def _is_uuid(value):
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


def _safe_back(request, fallback):
    back = request.POST.get("back") or ""
    if back and url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}):
        return back
    return reverse(fallback)


@login_required
@require_POST
def orders_assign_driver(request):
    ids = [i for i in request.POST.getlist("order") if _is_uuid(i)]
    back = _safe_back(request, "backoffice:cs_orders")
    if not ids:
        messages.error(request, "Tick the orders to give a driver.")
        return redirect(back)
    driver_id = request.POST.get("driver") or ""
    driver = None
    if driver_id:
        driver = Driver.objects.filter(pk=driver_id).first() if _is_uuid(driver_id) else None
        if driver is None:
            messages.error(request, "That driver no longer exists.")
            return redirect(back)
    try:
        assigned, skipped = cs_orders.assign_driver(ids, driver, request.user)
    except CsOrderError as exc:
        messages.error(request, " ".join(exc.errors))
        return redirect(back)
    if assigned:
        who = driver.name if driver else "no driver"
        messages.success(request, f"{len(assigned)} order{'s' if len(assigned) != 1 else ''} now with {who}: "
                                  f"{', '.join(assigned)}.")
    if skipped:
        messages.warning(request, "Not changed: " + "; ".join(skipped) + ".")
    return redirect(back)


@login_required
@require_POST
def order_reprint_slip(request, order_id):
    """Packers ask for an order's kitchen slip again from the orders list
    (owner, 2026-12-15) — the same rule as the take-order page's Reprint
    (cs_orders.request_reprint): a placed order whose slip has printed.  The
    CS tablet prints it within a minute."""
    cs = get_object_or_404(CsOrder, pk=order_id)
    try:
        cs = cs_orders.request_reprint(cs, request.user)
    except CsOrderError as exc:
        return JsonResponse({"ok": False, "errors": exc.errors}, status=400)
    return JsonResponse({"ok": True, "reference": cs.reference})


@login_required
@require_POST
def order_delivery_status(request, order_id):
    """Logistics sets where a delivery is on the road, from the orders list
    (cs_orders.set_delivery_status).  Only the logistic role (and admins) may
    post here (backoffice.middleware)."""
    get_object_or_404(CsOrder, pk=order_id)
    try:
        cs = cs_orders.set_delivery_status(order_id, request.POST.get("delivery_status", ""), request.user)
    except CsOrderError as exc:
        return JsonResponse({"ok": False, "errors": exc.errors}, status=400)
    at = timezone.localtime(cs.delivery_status_at) if cs.delivery_status_at else None
    return JsonResponse({"ok": True, "reference": cs.reference, "delivery_status": cs.delivery_status,
                         "label": cs.get_delivery_status_display() if cs.delivery_status else "Not set",
                         "at": f"{at:%d/%m %H:%M}" if at else "", "by": cs.delivery_status_by})


@login_required
@require_GET
def drivers_page(request):
    today = timezone.localdate()
    start = timezone.make_aware(datetime.datetime.combine(today, datetime.time.min))
    drivers = Driver.objects.annotate(
        upcoming=Count("cs_orders", filter=Q(cs_orders__status__in=("draft", "placed"),
                                             cs_orders__delivery_at__gte=start)))
    return render(request, "backoffice/cs_drivers.html", {
        "active": "cs_drivers", "hide_branch": True, "hide_dates": True, "drivers": drivers,
    })


def _driver_form(request, driver, mode):
    errors = []
    if request.method == "POST":
        driver.name = (request.POST.get("name") or "").strip()
        driver.phone = (request.POST.get("phone") or "").strip()
        driver.active = bool(request.POST.get("active"))
        try:
            driver.sort_order = int(request.POST.get("sort_order") or 0)
        except ValueError:
            errors.append("The order must be a whole number.")
        if not driver.name:
            errors.append("The driver needs a name.")
        elif Driver.objects.filter(name__iexact=driver.name).exclude(pk=driver.pk).exists():
            errors.append(f"There is already a driver called {driver.name}.")
        if not errors:
            driver.save()
            messages.success(request, f"{driver.name} saved.")
            return redirect("backoffice:cs_drivers")
    return render(request, "backoffice/cs_driver_form.html", {
        "active": "cs_drivers", "hide_branch": True, "hide_dates": True,
        "driver": driver, "mode": mode, "errors": errors,
    })


@login_required
def driver_new(request):
    return _driver_form(request, Driver(), "new")


@login_required
def driver_edit(request, driver_id):
    return _driver_form(request, get_object_or_404(Driver, pk=driver_id), "edit")
