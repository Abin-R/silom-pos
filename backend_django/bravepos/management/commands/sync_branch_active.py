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

The same run brings each branch's phone (``Branch.phone``) in line with its
phone history, so a number dated to start or end later changes on the day.

A switched branch that is linked to the CRM is switched there too, once the
change is saved here (``push_to_crm``).  A CRM that is down never undoes the
switch: the failure is printed and logged, and ``manage.py sync_crm_branches
--apply`` sends it later.  A branch not linked to the CRM is left alone there.
"""
from __future__ import annotations

import logging

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from bravepos import crm
from bravepos.models import Branch, current_branch_phone

logger = logging.getLogger(__name__)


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


def refresh_branch_phones(today, dry_run=False):
    """Return [(branch, phone)] for every branch whose ``phone`` is not the
    shop phone its history has in force today; writes them unless
    ``dry_run``.  A branch with no phone history is left alone."""
    changes = []
    with transaction.atomic():
        for b in Branch.objects.prefetch_related("phones").order_by("name"):
            rows = list(b.phones.all())
            if not rows:
                continue
            want = current_branch_phone(rows, today)
            if b.phone != want:
                changes.append((b, want))
                if not dry_run:
                    b.phone = want
                    b.save(update_fields=["phone", "updated_at"])
    return changes


def push_to_crm(changes):
    """Switch the CRM copy of every linked branch in ``changes``.  Returns
    ``(sent, failed)``: names, and ``(name, error)`` pairs.  Never raises."""
    sent, failed = [], []
    if not crm.is_configured():
        return sent, failed
    for b, want in changes:
        if not b.crm_branch_id:
            continue
        try:
            crm.update_branch(b.crm_branch_id, active=want)
        except crm.CrmError as exc:
            logger.warning("sync_branch_active: CRM branch #%s (%s) not switched %s — %s",
                           b.crm_branch_id, b.name, "on" if want else "off", exc)
            failed.append((b.name, str(exc)))
        else:
            sent.append(b.name)
    return sent, failed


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
        for b, phone in refresh_branch_phones(today, dry_run=opts["dry_run"]):
            self.stdout.write(f"  phone  {b.name}: {phone or '(none)'}")
        if opts["dry_run"] or not changes:
            return
        # After the transaction above has committed: the CRM follows a switch
        # that is already saved here.
        sent, failed = push_to_crm(changes)
        if sent or failed:
            self.stdout.write(f"  CRM: {len(sent)} switched, {len(failed)} failed")
        for name, error in failed:
            self.stdout.write(f"  CRM failed  {name}: {error} "
                              f"(manage.py sync_crm_branches --apply sends it later)")
