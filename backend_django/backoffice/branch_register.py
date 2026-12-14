"""Branch register: the master data and dated history that came over from the
shopify_django_app BRANCH_MASTER admin (region, type, open/close dates, the
location / manager / POS history), plus the branch's phone numbers.

Kept out of ``views.py`` on purpose — the branch views call in here for the
form half (parse, validate, save) and the list half (filters, CSV).

History rows are never deleted from the backoffice.  A manager who leaves or a
POS or a phone number that is replaced gets an end date; a typo is fixed by editing the row.  A
row the form no longer posts is left exactly as it is.
"""
from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal, InvalidOperation

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import Prefetch, Q
from django.http import HttpResponse
from django.utils import timezone

from bravepos.models import (
    BRANCH_DELIVERY_CHOICES, BRANCH_LOCATION_TYPE_CHOICES, BRANCH_PHONE_TYPE_CHOICES,
    BRANCH_POS_TYPE_CHOICES, BRANCH_REGION_CHOICES, BRANCH_STATUS_CHOICES, BRANCH_TYPE_CHOICES,
    Branch, BranchLocation, BranchManager, BranchPhone, BranchPosHistory,
    current_branch_phone, current_history_q,
)

# ── Register fields on Branch ───────────────────────────────────────────────
REGISTER_CHOICES = {
    "region": BRANCH_REGION_CHOICES,
    "branch_type": BRANCH_TYPE_CHOICES,
    "location_type": BRANCH_LOCATION_TYPE_CHOICES,
    "delivery_platform": BRANCH_DELIVERY_CHOICES,
}


def _parse_date(raw):
    """``(date|None, ok)`` from an <input type=date> value."""
    raw = (raw or "").strip()
    if not raw:
        return None, True
    try:
        return date.fromisoformat(raw), True
    except ValueError:
        return None, False


# (field, label, largest value the column holds)
GP_FIELDS = (
    ("gp_rate", "GP rate", Decimal("100")),
    ("gp_fix", "GP fix", Decimal("9999999999.99")),
)


def _parse_amount(raw):
    """``(Decimal|None, ok)`` from a number box; blank is None."""
    raw = (raw or "").strip().replace(",", "")
    if not raw:
        return None, True
    try:
        value = Decimal(raw)
    except InvalidOperation:
        return None, False
    if not value.is_finite():
        return None, False
    return value.quantize(Decimal("0.01")), True


def apply_register_form(b: Branch, post) -> list[str]:
    """Copy the "Branch register" panel onto ``b``.  Returns blocking errors.

    Only touches the register fields.  A POST without the panel's marker (an
    older form, a script) leaves them all as they are.
    """
    if "register_panel" not in post:
        return []
    errors = []
    b.branch_code = (post.get("branch_code") or "").strip()
    b.silom_branch_id = (post.get("silom_branch_id") or "").strip()
    for field, choices in REGISTER_CHOICES.items():
        value = (post.get(field) or "").strip()
        if value and value not in {c[0] for c in choices}:
            errors.append(f'"{value}" is not a valid {field.replace("_", " ")}.')
            continue
        setattr(b, field, value)
    for field, label in (("open_date", "Open date"), ("close_date", "Close date")):
        value, ok = _parse_date(post.get(field))
        if not ok:
            errors.append(f"{label} is not a valid date.")
            continue
        setattr(b, field, value)
    for field, label, top in GP_FIELDS:
        value, ok = _parse_amount(post.get(field))
        if not ok or (value is not None and not (0 <= value <= top)):
            errors.append(f"{label} must be a number from 0 to {top:,}.")
            continue
        setattr(b, field, value)
    return errors


def register_errors(b: Branch) -> list[str]:
    """Clashes and impossible dates in the register fields — form errors rather
    than the IntegrityError the unique constraints would otherwise raise."""
    errors = []
    if b.branch_code:
        clash = Branch.objects.filter(branch_code__iexact=b.branch_code).exclude(pk=b.pk).first()
        if clash:
            errors.append(f'Branch code "{b.branch_code}" already belongs to {clash.name}.')
    if b.silom_branch_id:
        clash = Branch.objects.filter(silom_branch_id=b.silom_branch_id).exclude(pk=b.pk).first()
        if clash:
            errors.append(f'Silom branch ID "{b.silom_branch_id}" already belongs to {clash.name}.')
    if b.open_date and b.close_date and b.close_date < b.open_date:
        errors.append("Close date is before the open date.")
    # The nightly sync_branch_active switches a dated branch on from its open
    # date through its close date, so an untick alone would be undone tonight.
    # The edit page asks first and clears the dates on "Proceed anyway"; this
    # catches a save that didn't go through that dialog.
    elif b.open_date and not b.active and not b.outside_dates:
        errors.append("Branch active is unticked, but the open and close dates keep this "
                      "branch active, so it would be switched back on tonight. Change the "
                      "dates, or clear both to keep it inactive.")
    return errors


# ── History tables ──────────────────────────────────────────────────────────
# One entry per history table: the POST prefix, the model, its editable fields
# and how each is read.  The template renders the tables explicitly; this is
# the one place that knows how a posted row becomes a model row.
# "preset" fields carry a value on a freshly added row (the phone type select
# starts on "Shop phone"), so they alone don't make a row count as filled in.
HISTORY = {
    "loc": {
        "model": BranchLocation,
        "label": "Location history",
        "fields": ["floor", "zone", "open_date", "close_date"],
        "dates": ("open_date", "close_date"),
        "related": "locations",
    },
    "mgr": {
        "model": BranchManager,
        "label": "Managers",
        "fields": ["manager_name", "manager_email", "manager_phone", "start_date", "end_date"],
        "dates": ("start_date", "end_date"),
        "related": "managers",
    },
    "pos": {
        "model": BranchPosHistory,
        "label": "POS history",
        "fields": ["pos_name", "pos_type", "start_date", "end_date"],
        "dates": ("start_date", "end_date"),
        "related": "pos_history",
    },
    "phone": {
        "model": BranchPhone,
        "label": "Phone numbers",
        "fields": ["phone_number", "phone_type", "start_date", "end_date"],
        "dates": ("start_date", "end_date"),
        "related": "phones",
        "preset": ("phone_type",),
    },
}
PHONE_TYPES = {c[0] for c in BRANCH_PHONE_TYPE_CHOICES}
PHONE_MAX = BranchPhone._meta.get_field("phone_number").max_length


def history_rows(b: Branch) -> dict:
    """The saved rows of each history table, for a GET of the edit page."""
    if b.pk is None or b._state.adding:
        return {key: [] for key in HISTORY}
    return {key: list(getattr(b, spec["related"]).all()) for key, spec in HISTORY.items()}


def parse_history(b: Branch, post) -> tuple[dict, list[str]]:
    """Read the history tables from the POST.

    Returns ``(rows, errors)``: ``rows`` maps each table to the model instances
    to show back on the form, in posted order, each with ``is_new`` set; only
    rows with something in them are kept.  Nothing is written here.

    Inputs come as parallel lists (``mgr__id``, ``mgr__manager_name``, …): every
    row renders every input, so position *i* of each list is row *i*.
    """
    rows, errors = {}, []
    existing_ids = set()
    if b.pk is not None and not b._state.adding:
        for spec in HISTORY.values():
            existing_ids |= {str(pk) for pk in
                             spec["model"].objects.filter(branch=b).values_list("pk", flat=True)}

    for key, spec in HISTORY.items():
        model, fields = spec["model"], spec["fields"]
        if f"{key}__id" not in post:
            # This table was not on the form — leave its rows alone.
            rows[key] = history_rows(b)[key]
            continue
        ids = post.getlist(f"{key}__id")
        columns = {f: post.getlist(f"{key}__{f}") for f in fields}
        saved = {str(r.pk): r for r in model.objects.filter(branch=b)} if existing_ids else {}
        out = []
        preset = spec.get("preset", ())
        for i, row_id in enumerate(ids):
            values = {f: (columns[f][i] if i < len(columns[f]) else "").strip() for f in fields}
            filled = any(v for f, v in values.items() if f not in preset)
            row_id = (row_id or "").strip()
            label = f"{spec['label']}, row {i + 1}"
            if row_id:
                if row_id not in saved:
                    errors.append(f"{label}: that row doesn't belong to this branch.")
                    continue
                obj = saved[row_id]
                obj.is_new = False
                if not filled:
                    # Emptying a saved row would wipe it — the same as deleting.
                    errors.append(f"{label} can't be emptied. Set an end date to close it instead.")
                    out.append(obj)
                    continue
            else:
                if not filled:
                    continue  # an added row left blank
                obj = model(branch=b)
                obj.is_new = True
            for f in fields:
                if f in spec["dates"]:
                    value, ok = _parse_date(values[f])
                    if not ok:
                        errors.append(f"{label}: {f.replace('_', ' ')} is not a valid date.")
                        continue
                    setattr(obj, f, value)
                else:
                    setattr(obj, f, values[f])
            start, end = (getattr(obj, d) for d in spec["dates"])
            if start and end and end < start:
                errors.append(f"{label}: the end date is before the start date.")
            if key == "mgr" and obj.manager_email:
                try:
                    validate_email(obj.manager_email)
                except ValidationError:
                    errors.append(f"{label}: \"{obj.manager_email}\" is not a valid email.")
            if key == "pos" and obj.pos_type and obj.pos_type not in {c[0] for c in BRANCH_POS_TYPE_CHOICES}:
                errors.append(f"{label}: \"{obj.pos_type}\" is not a POS type.")
            if key == "phone":
                if not obj.phone_number:
                    errors.append(f"{label}: the phone number is missing.")
                elif len(obj.phone_number) > PHONE_MAX:
                    errors.append(f"{label}: the phone number is longer than {PHONE_MAX} characters.")
                if obj.phone_type not in PHONE_TYPES:
                    errors.append(f"{label}: \"{obj.phone_type}\" is not a phone type.")
            out.append(obj)
        rows[key] = out
    return rows, errors


def shop_phone_after_save(b: Branch, rows: dict, today=None) -> str:
    """The shop phone ``b`` will have once ``rows`` (from ``parse_history``)
    are saved, for ``Branch.phone``.  Worked out before the branch is saved so
    the change lands in that one audited save.  A saved row the form did not
    post still counts, as it is left in place.  A branch with no phone history
    at all keeps the phone it has, as the nightly refresh does."""
    today = today or timezone.localdate()
    phones = list(rows.get("phone", []))
    if b.pk is not None and not b._state.adding:
        posted = {r.pk for r in phones}
        phones += [r for r in BranchPhone.objects.filter(branch=b) if r.pk not in posted]
    if not phones:
        return b.phone
    return current_branch_phone(phones, today)


def save_history(b: Branch, rows: dict) -> None:
    """Write the parsed rows: update the saved ones, create the new ones.
    Never deletes.  Call inside the same transaction as ``b.save()``."""
    for spec_rows in rows.values():
        for obj in spec_rows:
            obj.branch = b
            obj.save()


# ── List page: Directory ────────────────────────────────────────────────────
def _current_prefetches(today):
    return [
        Prefetch("managers",
                 queryset=BranchManager.objects.filter(current_history_q("start_date", "end_date", today))
                 .order_by("-start_date", "-created_at"),
                 to_attr="current_managers"),
        Prefetch("pos_history",
                 queryset=BranchPosHistory.objects.filter(current_history_q("start_date", "end_date", today))
                 .order_by("-start_date", "-created_at"),
                 to_attr="current_pos"),
        Prefetch("locations",
                 queryset=BranchLocation.objects.filter(current_history_q("open_date", "close_date", today))
                 .order_by("-open_date", "-created_at"),
                 to_attr="current_locations"),
    ]


DIRECTORY_FILTERS = ["region", "branch_type", "location_type", "delivery_platform",
                     "status", "pos_type", "manager", "year", "till", "q"]


def directory(request):
    """Branches for the Directory tab, filtered like the shopify admin list."""
    today = timezone.localdate()
    get = request.GET
    f = {k: (get.get(k) or "").strip() for k in DIRECTORY_FILTERS}
    qs = Branch.objects.all()
    for field in REGISTER_CHOICES:
        if f[field] == "none":
            qs = qs.filter(**{field: ""})
        elif f[field]:
            qs = qs.filter(**{field: f[field]})
    if f["status"] == "none":
        qs = qs.with_register_status("", today)
    elif f["status"]:
        qs = qs.with_register_status(f["status"], today)
    if f["pos_type"]:
        qs = qs.filter(Q(pos_history__pos_type=f["pos_type"])
                       & current_history_q("start_date", "end_date", today, prefix="pos_history__"))
    if f["manager"]:
        qs = qs.filter(Q(managers__manager_name=f["manager"])
                       & current_history_q("start_date", "end_date", today, prefix="managers__"))
    if f["year"].isdigit():
        qs = qs.filter(open_date__year=int(f["year"]))
    if f["till"] == "on":
        qs = qs.on_till(today)
    elif f["till"] == "off":
        qs = qs.filter(active=False)
    elif f["till"] == "dates":
        qs = qs.filter(active=True).exclude(pk__in=Branch.objects.on_till(today).values("pk"))
    if f["q"]:
        qs = qs.filter(Q(name__icontains=f["q"]) | Q(branch_code__icontains=f["q"])
                       | Q(code__icontains=f["q"]) | Q(silom_branch_id__icontains=f["q"]))
    rows = list(qs.distinct().prefetch_related(*_current_prefetches(today)).order_by("branch_code", "name"))
    # Branches with a code first (in code order), then the uncoded ones by name.
    rows.sort(key=lambda r: (r.branch_code == "", r.branch_code, r.name.lower()))
    for r in rows:
        r.manager_now = r.current_managers[0] if r.current_managers else None
        r.pos_now = r.current_pos[0] if r.current_pos else None
        r.location_now = r.current_locations[0] if r.current_locations else None

    managers = sorted(set(
        BranchManager.objects.filter(current_history_q("start_date", "end_date", today))
        .exclude(manager_name="").values_list("manager_name", flat=True)), key=str.lower)
    years = sorted({d.year for d in Branch.objects.exclude(open_date=None)
                    .values_list("open_date", flat=True)}, reverse=True)
    return {
        "rows": rows,
        "f": f,
        "filter_count": sum(1 for k, v in f.items() if v and k != "q"),
        "choices": {
            "region": BRANCH_REGION_CHOICES,
            "branch_type": BRANCH_TYPE_CHOICES,
            "location_type": BRANCH_LOCATION_TYPE_CHOICES,
            "delivery_platform": BRANCH_DELIVERY_CHOICES,
            "status": BRANCH_STATUS_CHOICES,
            "pos_type": BRANCH_POS_TYPE_CHOICES,
        },
        "managers": managers,
        "years": years,
    }


def directory_csv(rows) -> HttpResponse:
    response, writer = _csv("branches")
    writer.writerow(["Branch code", "Name", "Short code", "Region", "Type", "Location type",
                     "Delivery", "Open date", "Close date", "Status", "Active",
                     "Floor", "Zone", "Manager", "Manager email", "Manager phone",
                     "POS name", "POS type", "Silom branch ID", "GP rate (%)", "GP fix (THB)"])
    for r in rows:
        m, p, loc = r.manager_now, r.pos_now, r.location_now
        writer.writerow([
            r.branch_code, r.name, r.code, r.region, r.branch_type, r.get_location_type_display() if r.location_type else "",
            r.delivery_platform, r.open_date or "", r.close_date or "", r.register_status,
            ("Active, hidden by dates" if r.outside_dates else "Active") if r.active else "Inactive",
            loc.floor if loc else "", loc.zone if loc else "",
            m.manager_name if m else "", m.manager_email if m else "", m.manager_phone if m else "",
            p.pos_name if p else "", p.pos_type if p else "", r.silom_branch_id,
            "" if r.gp_rate is None else r.gp_rate, "" if r.gp_fix is None else r.gp_fix,
        ])
    return response


# ── List page: Managers / POS history / Phone numbers ──────────────────────
def history_list(request, key):
    """Every row of one history table across branches, for its list tab."""
    today = timezone.localdate()
    spec = HISTORY[key]
    model = spec["model"]
    start_f, end_f = spec["dates"]
    get = request.GET
    f = {k: (get.get(k) or "").strip()
         for k in ("branch", "current", "q", "manager", "pos_type", "phone_type")}
    qs = model.objects.select_related("branch")
    if f["branch"]:
        qs = qs.filter(branch_id=f["branch"]) if _is_uuid(f["branch"]) else qs.none()
    if f["current"] == "1":
        qs = qs.current(today)
    if key == "mgr":
        if f["manager"]:
            qs = qs.filter(manager_name=f["manager"])
        if f["q"]:
            qs = qs.filter(Q(manager_name__icontains=f["q"]) | Q(manager_email__icontains=f["q"])
                           | Q(manager_phone__icontains=f["q"]) | Q(branch__name__icontains=f["q"])
                           | Q(branch__branch_code__icontains=f["q"]))
    elif key == "phone":
        if f["phone_type"]:
            qs = qs.filter(phone_type=f["phone_type"])
        if f["q"]:
            qs = qs.filter(Q(phone_number__icontains=f["q"]) | Q(branch__name__icontains=f["q"])
                           | Q(branch__branch_code__icontains=f["q"]))
    else:
        if f["pos_type"]:
            qs = qs.filter(pos_type=f["pos_type"])
        if f["q"]:
            qs = qs.filter(Q(pos_name__icontains=f["q"]) | Q(branch__name__icontains=f["q"])
                           | Q(branch__branch_code__icontains=f["q"]))
    rows = list(qs.order_by("branch__branch_code", "branch__name", start_f, "created_at"))
    for r in rows:
        start, end = getattr(r, start_f), getattr(r, end_f)
        r.is_current = (start is None or start <= today) and (end is None or end >= today)
    managers = []
    if key == "mgr":
        managers = sorted(set(BranchManager.objects.exclude(manager_name="")
                              .values_list("manager_name", flat=True)), key=str.lower)
    return {
        "rows": rows,
        "f": f,
        "filter_count": sum(1 for k, v in f.items() if v and k != "q"),
        "all_branches": Branch.objects.order_by("name"),
        "managers": managers,
        "pos_types": BRANCH_POS_TYPE_CHOICES,
        "phone_types": BRANCH_PHONE_TYPE_CHOICES,
    }


def history_csv(key, rows) -> HttpResponse:
    if key == "mgr":
        response, writer = _csv("branch_managers")
        writer.writerow(["Branch code", "Branch", "Manager", "Email", "Phone", "Start date", "End date"])
        for r in rows:
            writer.writerow([r.branch.branch_code, r.branch.name, r.manager_name, r.manager_email,
                             r.manager_phone, r.start_date or "", r.end_date or ""])
    elif key == "phone":
        response, writer = _csv("branch_phone_numbers")
        writer.writerow(["Branch code", "Branch", "Phone number", "Type", "Start date", "End date"])
        for r in rows:
            writer.writerow([r.branch.branch_code, r.branch.name, r.phone_number,
                             r.get_phone_type_display(), r.start_date or "", r.end_date or ""])
    else:
        response, writer = _csv("branch_pos_history")
        writer.writerow(["Branch code", "Branch", "POS name", "POS type", "Start date", "End date"])
        for r in rows:
            writer.writerow([r.branch.branch_code, r.branch.name, r.pos_name, r.pos_type,
                             r.start_date or "", r.end_date or ""])
    return response


def _csv(name):
    response = HttpResponse(content_type="text/csv")
    filename = f"{name}_{timezone.localdate():%Y-%m-%d}.csv"
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response.write("﻿")  # UTF-8 BOM so Excel reads Thai names
    return response, csv.writer(response)


def _is_uuid(value) -> bool:
    import uuid
    try:
        uuid.UUID(str(value))
        return True
    except ValueError:
        return False
