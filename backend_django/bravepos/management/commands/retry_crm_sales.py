"""Send the CRM the loyalty calls a till could not make at the time.

A sale whose filing failed (CRM down or slow) earns no points and leaves any
reward on the bill unused in the CRM; a void that failed leaves the points in
place.  ``bravepos.loyalty`` keeps each such call on the order
(``Order.crm_retry``); this sends them again.  The receipt id is the CRM's
idempotency key and its void is idempotent, so a repeat is safe.

After ``loyalty.RETRY_LIMIT`` tries or ``RETRY_WINDOW_HOURS`` it gives up and
logs an error, which Sentry raises.

Cron (prod), every 5 minutes:
    */5 * * * * cd .../backend_django && .../python manage.py retry_crm_sales \
        >> .../backend_django/logs/crm_retry.log 2>&1
"""
from collections import Counter

from django.core.management.base import BaseCommand
from django.utils import timezone

from bravepos import loyalty
from bravepos.models import Order


class Command(BaseCommand):
    help = "Retry CRM loyalty calls (sale filings, voids) that failed at the till."

    def handle(self, *args, **options):
        # Given-up rows stay owed (for whoever puts them right by hand) but are
        # skipped here; filtered in Python because a JSON key lookup treats a
        # missing key differently on SQLite and Postgres.
        owed = (Order.objects.filter(crm_retry__isnull=False)
                .select_related("branch").order_by("created_at"))
        results = Counter()
        for order in owed.iterator():
            if (order.crm_retry or {}).get("gave_up"):
                continue
            results[loyalty.retry_owed(order)] += 1
        if set(results) - {"skipped"}:
            self.stdout.write("%s %s" % (
                timezone.now().strftime("%Y-%m-%d %H:%M"),
                ", ".join("%s %d" % kv for kv in sorted(results.items()))))
