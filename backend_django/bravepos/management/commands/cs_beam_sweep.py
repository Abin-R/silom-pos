"""Record Beam payments on CS orders whose page nobody has open.

A customer pays a CS order's Beam link whenever they get to it — often after
CS has moved on.  The take-order page checks its own order while it is open;
this catches the rest.  A draft paid in full is placed (its sale rung up, its
kitchen slip due); a top-up settles what an edit added.

    python manage.py cs_beam_sweep            # every 2 minutes from cron

Only orders with a link still open, made in the last 7 days, are checked.
"""
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from bravepos import cs_orders
from bravepos.models import CsOrder

WINDOW_DAYS = 7


class Command(BaseCommand):
    help = "Record Beam payments on customer-service orders."

    def handle(self, *args, **options):
        since = timezone.now() - timedelta(days=WINDOW_DAYS)
        checked = placed = 0
        for cs in CsOrder.objects.filter(status__in=("draft", "placed"), updated_at__gte=since):
            if not any(l.get("status") in ("active", "disabled") and not l.get("recorded")
                       for l in cs.beam_links or []):
                continue
            checked += 1
            was = cs.status
            try:
                cs = cs_orders.sync_beam_links(cs)
            except cs_orders.CsOrderError as exc:
                self.stderr.write(f"{cs.reference}: {exc}")
                continue
            if was == "draft" and cs.status == "placed":
                placed += 1
                self.stdout.write(f"{cs.reference} paid and placed as {cs.order.order_number}")
        self.stdout.write(f"checked {checked}, placed {placed}")
