"""Post the daily "periodic stock check overdue" message to Retail Audit Alerts.

See ``bravepos.periodic_check_alerts``.  Run once a day, e.g. 10:00 Bangkok:

    0 3 * * * cd ~/silom-pos/backend_django && <venv>/python manage.py periodic_check_alerts \
        >> logs/periodic_check_alerts.log 2>&1

Each missed deadline is reported once; running it again does not repeat it.
Test sends go to Bot Testing: ``--group MzM0NzQ2MjIyOTM5``.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand
from django.utils import timezone

from bravepos import periodic_check_alerts


class Command(BaseCommand):
    help = "Alert Retail Audit Alerts about branches late with their periodic stock check."

    def add_arguments(self, parser):
        parser.add_argument("--group", help="SeaTalk group id (default: Retail Audit Alerts)")
        parser.add_argument("--dry-run", action="store_true",
                            help="Print the message; post nothing and mark nothing as reported.")

    def handle(self, *args, **opts):
        today = timezone.localdate()
        text, sent = periodic_check_alerts.run(today, group=opts["group"], dry_run=opts["dry_run"])
        stamp = timezone.localtime().strftime("%Y-%m-%d %H:%M")
        if text is None:
            self.stdout.write(f"{stamp} no branch is late")
            return
        self.stdout.write(text)
        if opts["dry_run"]:
            self.stdout.write(f"{stamp} dry run: not posted")
        else:
            self.stdout.write(f"{stamp} {'posted' if sent else 'NOT posted (SeaTalk unset or refused)'}")
