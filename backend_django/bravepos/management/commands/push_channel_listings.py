"""Create the products staff ticked for Grab or TikTok Shop (bravepos.channels).

Cron, every minute:

    * * * * * cd /srv/bravepos && .venv/bin/python manage.py push_channel_listings >> /var/log/bravepos/channels.log 2>&1
"""
from django.core.management.base import BaseCommand

from bravepos import channels


class Command(BaseCommand):
    help = "Create queued products on Grab and TikTok Shop."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=10)

    def handle(self, *args, **opts):
        for listing, ok, message in channels.run_pending(limit=opts["limit"]):
            label = f"{listing.get_channel_display()} · {listing.product.name}"
            if listing.channel == "grab" and listing.product.branch:
                label += f" @ {listing.product.branch.name}"
            if ok:
                self.stdout.write(f"created {label} → {listing.external_id}")
            else:
                self.stderr.write(f"FAILED {label}: {message}")
