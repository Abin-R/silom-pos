"""Import the branch register from the shopify_django_app admin.

Input is the four CSVs that admin's "Export as CSV" action downloads (one per
table: Branch masters, Branch details, Branch managers, Branch pos).  Headers
are matched loosely ("Branch ID" / "Branch code", any case), and choice
columns accept either the stored value or its label.

    manage.py import_branch_register --master m.csv --details d.csv \\
        --managers mg.csv --pos p.csv            # dry run: report only
    manage.py import_branch_register ... --apply # write

Rules — this import only ever adds:

* A shopify branch is matched to a bravepos branch by, in order: the same
  branch code; the same Silom branch ID; its BravePOS POS name = the bravepos
  branch name; its branch name = the bravepos branch name (case-insensitive).
  A step that finds more than one candidate makes the row ambiguous — skipped.
* Matched branch: only *blank* register fields are filled.  Nothing else on
  the branch is touched, and a value that differs is reported as a conflict
  and kept.
* Unmatched branch: created with ``active=False`` (not on the till sign-in
  screen) through the normal create path, so it gets the same staff, payment
  types and stock reasons as a branch added in the backoffice.
* History rows are inserted only when the same row is not already there, so
  running it again adds nothing twice.  Nothing is ever deleted.
"""
from __future__ import annotations

import csv
from collections import defaultdict
from datetime import date, datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from bravepos.models import (
    BRANCH_DELIVERY_CHOICES, BRANCH_LOCATION_TYPE_CHOICES, BRANCH_POS_TYPE_CHOICES,
    BRANCH_REGION_CHOICES, BRANCH_TYPE_CHOICES,
    Branch, BranchLocation, BranchManager, BranchPosHistory,
)

ALIASES = {
    "branch_id": "branch_code",
    "code": "branch_code",
    "region": "branch_region",
    "silom_id": "silom_branch_id",
    "name": "branch_name",
}

REGISTER_FIELDS = [
    # (csv column, Branch field, choices or None)
    ("branch_region", "region", BRANCH_REGION_CHOICES),
    ("branch_type", "branch_type", BRANCH_TYPE_CHOICES),
    ("location_type", "location_type", BRANCH_LOCATION_TYPE_CHOICES),
    ("delivery_platform", "delivery_platform", BRANCH_DELIVERY_CHOICES),
    ("open_date", "open_date", None),
    ("close_date", "close_date", None),
    ("silom_branch_id", "silom_branch_id", None),
]


def _key(header: str) -> str:
    k = "_".join((header or "").strip().lower().replace("-", " ").split())
    return ALIASES.get(k, k)


def read_csv(path):
    if not path:
        return []
    try:
        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            return [{_key(k): (v or "").strip() for k, v in row.items() if k} for row in reader]
    except OSError as exc:
        raise CommandError(f"Can't read {path}: {exc}")


def parse_date(raw):
    raw = (raw or "").strip()
    if not raw or raw in {"-", "—", "None"}:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%m/%d/%Y", "%b. %d, %Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    raise ValueError(raw)


def parse_choice(raw, choices):
    raw = (raw or "").strip()
    if not raw:
        return ""
    for value, label in choices:
        if raw.lower() in (value.lower(), label.lower()):
            return value
    raise ValueError(raw)


class Command(BaseCommand):
    help = "Import the branch register (master + history) from shopify admin CSV exports."

    def add_arguments(self, parser):
        parser.add_argument("--master", required=True, help="Branch masters CSV")
        parser.add_argument("--details", help="Branch details CSV (floor / zone)")
        parser.add_argument("--managers", help="Branch managers CSV")
        parser.add_argument("--pos", help="Branch pos CSV")
        parser.add_argument("--apply", action="store_true", help="Write. Without it, report only.")

    def handle(self, *args, **opts):
        master = read_csv(opts["master"])
        children = {
            "details": read_csv(opts.get("details")),
            "managers": read_csv(opts.get("managers")),
            "pos": read_csv(opts.get("pos")),
        }
        if master and "branch_code" not in master[0]:
            raise CommandError(f"Master CSV has no branch code column. Columns: {list(master[0])}")

        self.report = defaultdict(list)
        apply = opts["apply"]
        with transaction.atomic():
            plan = self.match(master, children["pos"])
            branch_for = self.apply_master(plan, apply)
            self.apply_history(children, branch_for, apply)
            if not apply:
                transaction.set_rollback(True)
        self.print_report(apply)

    # ── Matching ────────────────────────────────────────────────────────
    def match(self, master, pos_rows):
        bravepos_names = defaultdict(set)
        for r in pos_rows:
            if (r.get("pos_type") or "").lower() == "bravepos" and r.get("pos_name"):
                bravepos_names[r.get("branch_code", "")].add(r["pos_name"].lower())

        branches = list(Branch.objects.all())
        by_code = {b.branch_code.lower(): b for b in branches if b.branch_code}
        by_silom = {b.silom_branch_id: b for b in branches if b.silom_branch_id}
        by_name = defaultdict(list)
        for b in branches:
            by_name[b.name.strip().lower()].append(b)

        plan, claimed = [], defaultdict(list)
        seen_codes = set()
        for row in master:
            code = row.get("branch_code", "")
            name = row.get("branch_name", "")
            if not code:
                self.report["skipped"].append(f"(no code) {name}: row has no branch code")
                continue
            if code.lower() in seen_codes:
                self.report["skipped"].append(f"{code} {name}: branch code appears twice in the master CSV")
                continue
            seen_codes.add(code.lower())

            target, how, ambiguous = None, "", False
            steps = [
                ("branch code", [by_code[code.lower()]] if code.lower() in by_code else []),
                ("Silom ID", [by_silom[row["silom_branch_id"]]]
                 if row.get("silom_branch_id") in by_silom else []),
                ("BravePOS name", [b for n in bravepos_names.get(code, ()) for b in by_name.get(n, [])]),
                ("branch name", by_name.get(name.strip().lower(), []) if name else []),
            ]
            for label, found in steps:
                found = list({b.pk: b for b in found}.values())
                if len(found) == 1:
                    target, how = found[0], label
                    break
                if len(found) > 1:
                    ambiguous = True
                    self.report["ambiguous"].append(
                        f"{code} {name}: {label} matches {len(found)} branches "
                        f"({', '.join(b.name for b in found)})")
                    break
            if ambiguous:
                continue
            plan.append({"row": row, "branch": target, "how": how})
            if target:
                claimed[target.pk].append(code)

        # One bravepos branch claimed by two shopify branches: neither is safe.
        doubled = {pk for pk, codes in claimed.items() if len(codes) > 1}
        kept = []
        for item in plan:
            if item["branch"] and item["branch"].pk in doubled:
                b = item["branch"]
                self.report["ambiguous"].append(
                    f"{item['row']['branch_code']} {item['row'].get('branch_name', '')}: "
                    f"bravepos branch \"{b.name}\" is also matched by {', '.join(claimed[b.pk])}")
                continue
            kept.append(item)
        return kept

    # ── Master rows ─────────────────────────────────────────────────────
    def parsed_register(self, row, label):
        values = {"branch_code": row["branch_code"]}
        for col, field, choices in REGISTER_FIELDS:
            raw = row.get(col, "")
            try:
                if field in ("open_date", "close_date"):
                    values[field] = parse_date(raw)
                elif choices:
                    values[field] = parse_choice(raw, choices)
                else:
                    values[field] = raw
            except ValueError:
                self.report["warnings"].append(f"{label}: {col} \"{raw}\" not understood — left blank")
                values[field] = None if field.endswith("_date") else ""
        return values

    def apply_master(self, plan, apply):
        branch_for = {}
        taken_silom = {b.silom_branch_id: b for b in Branch.objects.exclude(silom_branch_id="")}
        names = {n.lower() for n in Branch.objects.values_list("name", flat=True)}
        for item in plan:
            row, b = item["row"], item["branch"]
            code = row["branch_code"]
            label = f"{code} {row.get('branch_name', '')}".strip()
            values = self.parsed_register(row, label)
            sid = values.get("silom_branch_id")
            if sid and sid in taken_silom and (b is None or taken_silom[sid].pk != b.pk):
                self.report["conflicts"].append(
                    f"{label}: Silom ID {sid} already on \"{taken_silom[sid].name}\" — not set")
                values["silom_branch_id"] = ""

            if b is not None:
                changes = []
                for field, new in values.items():
                    old = getattr(b, field)
                    if new in (None, ""):
                        continue
                    if old in (None, ""):
                        setattr(b, field, new)
                        changes.append(f"{field}={new}")
                    elif str(old).lower() != str(new).lower():
                        self.report["conflicts"].append(
                            f"{label} → \"{b.name}\": {field} is \"{old}\" here, \"{new}\" in shopify — kept \"{old}\"")
                if changes:
                    b.save()
                self.report["matched"].append(
                    f"{label} → \"{b.name}\" (by {item['how']})"
                    + (f": fills {', '.join(changes)}" if changes else ": nothing to fill"))
                branch_for[code] = b
            else:
                name = (row.get("branch_name") or "").strip() or code
                if name.lower() in names:
                    name = f"{name} ({code})"
                names.add(name.lower())
                b = Branch(name=name[:120], active=False, **values)
                b.save()
                if sid:
                    taken_silom[sid] = b
                self.report["created"].append(
                    f"{label} → new branch \"{name}\" (till login off)"
                    + (f", status {b.register_status}" if b.register_status else ""))
                branch_for[code] = b
        return branch_for

    # ── History rows ────────────────────────────────────────────────────
    def apply_history(self, children, branch_for, apply):
        specs = [
            ("details", BranchLocation, "location",
             [("floor", "floor"), ("zone", "zone")], ("open_date", "close_date"), ("floor", "zone", "open_date")),
            ("managers", BranchManager, "manager",
             [("manager_name", "manager_name"), ("manager_email", "manager_email"),
              ("manager_phone", "manager_phone")], ("start_date", "end_date"), ("manager_name", "start_date")),
            ("pos", BranchPosHistory, "POS",
             [("pos_name", "pos_name"), ("pos_type", "pos_type")], ("start_date", "end_date"),
             ("pos_name", "pos_type", "start_date")),
        ]
        for name, model, noun, text_fields, date_fields, identity in specs:
            added = skipped = 0
            for i, row in enumerate(children[name], start=2):
                code = row.get("branch_code", "")
                b = branch_for.get(code)
                if b is None:
                    self.report["history_unmatched"].append(
                        f"{name} line {i}: branch {code or '(blank)'} wasn't imported — row skipped")
                    continue
                values = {}
                for col, field in text_fields:
                    values[field] = row.get(col, "")
                if "pos_type" in values:
                    try:
                        values["pos_type"] = parse_choice(values["pos_type"], BRANCH_POS_TYPE_CHOICES)
                    except ValueError:
                        self.report["warnings"].append(
                            f"{name} line {i}: POS type \"{values['pos_type']}\" not understood — left blank")
                        values["pos_type"] = ""
                for field in date_fields:
                    try:
                        values[field] = parse_date(row.get(field, ""))
                    except ValueError:
                        self.report["warnings"].append(
                            f"{name} line {i}: {field} \"{row.get(field)}\" not understood — left blank")
                        values[field] = None
                if not any(v not in (None, "") for v in values.values()):
                    continue
                lookup = {f: values[f] for f in identity}
                if model.objects.filter(branch=b, **lookup).exists():
                    skipped += 1
                    continue
                model.objects.create(branch=b, **values)
                added += 1
            self.report["history"].append(
                f"{noun} rows: {added} to add, {skipped} already there")

    # ── Output ──────────────────────────────────────────────────────────
    def print_report(self, apply):
        out = self.stdout
        sections = [
            ("matched", "Matched to an existing branch"),
            ("created", "New branches"),
            ("conflicts", "Conflicts (bravepos value kept)"),
            ("ambiguous", "Ambiguous — skipped, fix by hand"),
            ("skipped", "Skipped rows"),
            ("warnings", "Values not understood"),
            ("history", "History"),
            ("history_unmatched", "History rows with no imported branch"),
        ]
        for key, title in sections:
            lines = self.report.get(key) or []
            out.write(self.style.MIGRATE_HEADING(f"\n{title} ({len(lines)})"))
            for line in lines:
                out.write(f"  {line}")
        out.write("")
        if apply:
            out.write(self.style.SUCCESS("Written."))
        else:
            out.write(self.style.WARNING("Dry run — nothing was written. Re-run with --apply to write."))
