"""Switch each dated branch's "Branch active" on or off from its dates.

A branch with an open date is active from its open date through its close
date (inclusive; no close date = no end) and inactive outside them.  A branch
with no open date is never touched: the test branches and the old event
pop-ups are switched by hand.

Runs nightly just after midnight Bangkok time (cron), so a branch comes on
the day it opens and goes off the day after it closes:

    python manage.py sync_branch_active --dry-run
    python manage.py sync_branch_active

Each change is a normal ``save()``, so it lands in the audit log like an edit
on the branch page.  To keep a dated branch off (or on), change its dates.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from bravepos.models import Branch


def branch_should_be_active(branch, today) -> bool:
    if branch.open_date and today < branch.open_date:
        return False
    if branch.close_date and today > branch.close_date:
        return False
    return True


def sync_branch_active(today=None, dry_run=False):
    """Return [(branch, new_active)] for every dated branch whose switch
    disagrees with its dates; writes them unless ``dry_run``."""
    today = today or timezone.localdate()
    changes = []
    with transaction.atomic():
        for b in Branch.objects.exclude(open_date=None).order_by("name"):
            want = branch_should_be_active(b, today)
            if b.active != want:
                changes.append((b, want))
                if not dry_run:
                    b.active = want
                    b.save(update_fields=["active", "updated_at"])
    return changes


class Command(BaseCommand):
    help = "Switch dated branches active/inactive from their open and close dates."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Report only; change nothing.")

    def handle(self, *args, **opts):
        today = timezone.localdate()
        changes = sync_branch_active(today=today, dry_run=opts["dry_run"])
        on = [b.name for b, want in changes if want]
        off = [b.name for b, want in changes if not want]
        self.stdout.write(f"{timezone.now():%Y-%m-%d %H:%M} — {today}: "
                          f"{len(on)} switched on, {len(off)} switched off"
                          + (" (dry run, nothing written)" if opts["dry_run"] else ""))
        for name in on:
            self.stdout.write(f"  on   {name}")
        for name in off:
            self.stdout.write(f"  off  {name}")
