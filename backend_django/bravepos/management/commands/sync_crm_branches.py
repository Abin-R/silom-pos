"""Compare the CRM's copy of the branches with BravePOS, and put it right.

BravePOS is where branches are managed; the branch form sends a change to the
CRM when it is saved (bravepos.crm_branch_sync).  When the CRM was down at that
moment, its copy is left behind — this is the repair.

    manage.py sync_crm_branches            # report only, changes nothing
    manage.py sync_crm_branches --apply    # send name / active where they differ

Only branches already linked (``Branch.crm_branch_id``) are touched, and only
their name and active flag.  Unlinked branches are listed, not created: linking
an existing CRM branch to the right BravePOS branch is a decision for a person.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from bravepos import crm
from bravepos.models import Branch


class Command(BaseCommand):
    help = "Report (or, with --apply, fix) CRM branches whose name or active flag differs from BravePOS."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Send the differences to the CRM.")

    def handle(self, *args, **options):
        if not crm.is_configured():
            raise CommandError("CRM_API_KEY is not set; there is no CRM to compare with.")
        try:
            rows = {int(r["id"]): r for r in crm.list_branches()}
        except crm.CrmError as exc:
            raise CommandError(str(exc))

        apply = options["apply"]
        differ = sent = failed = 0
        for b in Branch.objects.exclude(crm_branch_id=None).order_by("name"):
            row = rows.get(b.crm_branch_id)
            if row is None:
                self.stdout.write(f"  MISSING  {b.name}: CRM branch #{b.crm_branch_id} is not in the CRM")
                continue
            changes = {}
            if (row.get("name") or "").strip() != b.name.strip():
                changes["name"] = b.name
            if bool(row.get("active")) != bool(b.active):
                changes["active"] = b.active
            if not changes:
                continue
            differ += 1
            what = ", ".join(f"{k}: {row.get(k)!r} -> {v!r}" for k, v in changes.items())
            if not apply:
                self.stdout.write(f"  DIFFERS  {b.name} (CRM #{b.crm_branch_id}): {what}")
                continue
            try:
                crm.update_branch(b.crm_branch_id, **changes)
            except crm.CrmError as exc:
                failed += 1
                self.stdout.write(f"  FAILED   {b.name} (CRM #{b.crm_branch_id}): {exc}")
            else:
                sent += 1
                self.stdout.write(f"  UPDATED  {b.name} (CRM #{b.crm_branch_id}): {what}")

        unlinked = Branch.objects.filter(crm_branch_id=None).count()
        linked_ids = set(Branch.objects.exclude(crm_branch_id=None)
                         .values_list("crm_branch_id", flat=True))
        crm_only = [r for i, r in rows.items() if i not in linked_ids]
        self.stdout.write(
            f"{differ} linked branch(es) differ"
            + (f", {sent} updated, {failed} failed" if apply else " (report only; --apply to send)")
            + f". {unlinked} BravePOS branch(es) not linked; "
            f"{len(crm_only)} CRM branch(es) not linked to BravePOS.")
        if failed:
            raise CommandError(f"{failed} update(s) failed.")
