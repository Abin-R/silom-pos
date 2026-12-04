"""JSON endpoints behind the backoffice's take-order page (CS orders).

Every rule lives in ``bravepos.cs_orders``; these only parse, call and answer.
A refusal is ``400 {"errors": [...]}`` worded for CS.  Signed-in backoffice
users only; the limited roles (viewer, packer, …) are kept out by
``ViewerAccessMiddleware`` like every other page they are not listed for.
"""
from __future__ import annotations

import json
from decimal import Decimal

from django.contrib.auth.decorators import login_required
from django.http import Http404, HttpResponse, JsonResponse
from django.conf import settings
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_GET, require_POST

from bravepos import cs_orders, images
from bravepos.cs_orders import CsOrderError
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
        "extra_discount": _money(cs.extra_discount), "extra_discount_reason": cs.extra_discount_reason,
        "extra_charge": _money(cs.extra_charge), "extra_charge_reason": cs.extra_charge_reason,
        "crm_reward": cs.crm_reward, "reward_discount": _money(cs.reward_discount),
        "goods_total": _money(cs.goods_total), "total": _money(cs.total),
        "paid_amount": _money(cs.paid_amount), "outstanding": _money(cs.outstanding),
        "payment_method": cs.payment_method, "beam_links": cs.beam_links,
        "slips": [{"id": str(s.id), "url": f"/backoffice/cs/api/orders/{cs.id}/slips/{s.id}.jpg",
                   "by": s.uploaded_by_name} for s in cs.slips.all()] if cs.pk else [],
        "customer_note": cs.customer_note, "internal_note": cs.internal_note,
        "tax_invoice": cs.tax_invoice,
        "needs_reprint": cs.needs_reprint,
        "placing_errors": cs_orders.placing_errors(cs) if cs.status == "draft" else [],
        "summary": {"th": cs_orders.summary(cs, "th"), "en": cs_orders.summary(cs, "en")},
        "created_by": cs.created_by_name, "updated_by": cs.updated_by_name,
    }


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
    return JsonResponse({"quote": _money(result["quote"]), "fee": _money(result["fee"])})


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
            cs = cs_orders.sync_beam_links(cs, request.user)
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
    cs = _order(order_id)
    upload = request.FILES.get("slip")
    if upload is None:
        return _refused(["Choose a slip photo."])
    try:
        cs_orders.add_slip(cs, upload, request.user)
    except images.InvalidImage:
        return _refused([f"{upload.name} is not an image."])
    return JsonResponse(order_json(cs))


@login_required
@require_GET
def order_slip_image(request, order_id, slip_id):
    slip = CsSlip.objects.filter(pk=slip_id, cs_order_id=order_id).first()
    if slip is None:
        raise Http404
    response = HttpResponse(bytes(slip.data), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=3600"
    return response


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
    return JsonResponse({
        "branch": {"id": str(branch.id), "name": branch.name},
        "sources": [{"code": c, "label": l, "needs_chat_link": n} for c, (l, n) in cs_orders.SOURCES.items()],
        "tags": [{"code": c, "label": l} for c, l in cs_orders.TAGS.items()],
        "payment_methods": [{"code": c, "label": l} for c, l in CsOrder.PAYMENT_CHOICES],
        "drivers": [{"id": str(d.id), "name": d.name} for d in Driver.objects.filter(active=True)],
        "pickup_branches": [{"id": str(b.id), "name": b.name}
                            for b in Branch.objects.filter(active=True, is_cs=False).order_by("name")],
        "products": [{"id": str(p.id), "name": p.name, "name_th": p.name_th, "price": str(p.price),
                      "category": p.category.name if p.category_id else "",
                      "image": p.image_url if (p.image_url or "").startswith("http") else ""}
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
        "maps_key": getattr(settings, "GOOGLE_MAPS_BROWSER_KEY", ""),
    })
