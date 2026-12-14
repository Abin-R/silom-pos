"""Tell Retail Audit Alerts which branches are late with their periodic stock check.

Each branch must save a Periodic stock check (backoffice → Inventory
management) every ``period_days``: 7 days in Bangkok (``Branch.region`` "BKK"),
30 days anywhere else, blank region included.  A branch is late once the day
after its deadline begins: checked on the 1st, a BKK branch is due by the 8th
and reported from the 9th.

``run`` is called once a day (``manage.py periodic_check_alerts``).  It posts
one message listing the branches that became late since the last run.  Each
missed deadline is reported once only: no daily reminder.  The branch is
reported again only after it saves a check and then misses the next deadline.
Only active shops are watched: ``Branch.active``, status Active in the
branch register (a branch with no open date is not), not a test branch
(``Branch.is_test``) and not a CS team branch (``Branch.is_cs``: it keeps
no shelf to count — its orders are made by the kitchen).  A
branch with no order since its clock started is not reported: a shop that
sold nothing has nothing to count.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Max
from django.urls import reverse
from django.utils import timezone

from . import seatalk
from .models import (
    BRANCH_STATUS_ACTIVE, Branch, Order, PeriodicCheckWatch, PeriodicStockCheck,
)

BKK_PERIOD_DAYS = 7
OTHER_PERIOD_DAYS = 30


def group_id() -> str:
    """Retail Audit Alerts: the group the "Other" discount alerts go to
    (``SEATALK_DISCOUNT_GROUP_ID``).  Unset on a dev box, so nothing posts."""
    return seatalk.discount_group_id()


def period_days(branch) -> int:
    return BKK_PERIOD_DAYS if (branch.region or "").strip().upper() == "BKK" else OTHER_PERIOD_DAYS


def watched_branches(today):
    """Active shops only: "Branch active" ticked, status Active in the branch
    register (today between its open and close dates), not a test branch and
    not a CS team branch (owner, 2026-12-09: stock checks do not apply to it).
    A branch with no open date, Upcoming or Closed is never alerted."""
    return (Branch.objects.with_register_status(BRANCH_STATUS_ACTIVE, today)
            .filter(active=True, is_test=False, is_cs=False)
            .order_by("name"))


def sold_since(branch, start) -> bool:
    """Any order (cancelled ones aside) from the first day of ``start`` on."""
    since = timezone.make_aware(datetime.combine(start, time.min))
    return (Order.objects.filter(branch=branch, created_at__gte=since)
            .exclude(status="cancel").exists())


def late_branches(today=None):
    """``[(branch, watch, last_check or None, due_date)]`` for every branch
    whose deadline has passed and that took an order since its clock started.  Starts the watch of a branch seen for the
    first time, so its clock runs from ``today``."""
    today = today or timezone.localdate()
    branches = list(watched_branches(today))
    watches = {w.branch_id: w for w in PeriodicCheckWatch.objects.filter(branch__in=branches)}
    latest = dict(PeriodicStockCheck.objects.filter(branch__in=branches)
                  .values("branch").annotate(at=Max("created_at")).values_list("branch", "at"))
    late = []
    for b in branches:
        watch = watches.get(b.pk)
        if watch is None:
            watch = PeriodicCheckWatch.objects.create(branch=b, since=today)
        last_at = latest.get(b.pk)
        start = timezone.localtime(last_at).date() if last_at else watch.since
        due = start + timedelta(days=period_days(b))
        if today > due and sold_since(b, start):
            last = (PeriodicStockCheck.objects.filter(branch=b).order_by("-created_at").first()
                    if last_at else None)
            late.append((b, watch, last, due))
    return late


def build_alert(late, today):
    url = settings.BRAVEPOS["PUBLIC_BASE_URL"].rstrip("/") + reverse("backoffice:periodic_check")
    n = len(late)
    lines = [
        "BravePOS: periodic stock check overdue",
        f"{n} branch{'es' if n != 1 else ''} did not do a periodic stock check in time "
        f"(BKK every {BKK_PERIOD_DAYS} days, other regions every {OTHER_PERIOD_DAYS} days):",
        "",
    ]
    for b, watch, last, due in late:
        region = b.region or "no region"
        if last is not None:
            when = timezone.localtime(last.created_at).date()
            seen = (f"last check {when:%d/%m/%Y} by {last.created_by or '—'}, "
                    f"{(today - when).days} days ago")
        else:
            seen = f"no check since {watch.since:%d/%m/%Y}"
        lines.append(f"• {b.name} ({region}) — {seen}; was due {due:%d/%m/%Y}")
    lines += ["", f"Do it here: {url}"]
    return "\n".join(lines)


def run(today=None, group=None, dry_run=False):
    """Post today's message.  Returns ``(text or None, sent)``.

    A branch already reported for its current missed deadline is left out:
    every alert is sent after the deadline, so ``last_alerted_on > due``
    means this one was already reported.  Branches are marked reported only
    once SeaTalk took the message, so a failed post is tried again on the
    next run."""
    today = today or timezone.localdate()
    late = [row for row in late_branches(today)
            if row[1].last_alerted_on is None or row[1].last_alerted_on <= row[3]]
    if not late:
        return None, False
    text = build_alert(late, today)
    if dry_run:
        return text, False
    sent = seatalk.send_group_text(group or group_id(), text)
    if sent:
        PeriodicCheckWatch.objects.filter(pk__in=[w.pk for _b, w, _l, _d in late]).update(
            last_alerted_on=today)
    return text, sent
