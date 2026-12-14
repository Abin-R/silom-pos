"""Go-live: bring drivers, TikTok links and open orders over from Shopster.

    manage.py shopster_cutover drivers            # dry run: says what it would do
    manage.py shopster_cutover all --apply        # drivers, tiktok, products, then orders

Steps (bravepos.shopster_import has the rules): ``drivers``, ``tiktok``,
``products``, ``orders`` — in that order, because products must exist before
the orders that contain them, and drivers before the orders that name them.
``products``: what CS sold since ``--products-since`` (default 1 Nov 2026) or
has still to deliver, created at the CS branch (Removed elsewhere) with its
variants as add-ons.
Without ``--apply`` everything runs in a transaction that is rolled back, so
the report is exact and nothing is written.  Safe to run again.

Needs the CS branch (Branches → "CS team branch" ticked) with BIO HOUSE's
products already copied to it (Sync products).
"""
import datetime

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from bravepos import cs_orders, shopster_import

STEPS = ("drivers", "tiktok", "products", "orders")
PRODUCTS_SINCE = "2026-11-01"   # owner, 2026-12-09


class Rollback(Exception):
    pass


class Command(BaseCommand):
    help = "Bring drivers, TikTok SKU links and open orders over from Shopster (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("step", choices=STEPS + ("all",))
        parser.add_argument("--apply", action="store_true", help="Write. Without it nothing is saved.")
        parser.add_argument("--since", help="Orders delivering on or after this date (YYYY-MM-DD, Bangkok). "
                                            "Default: today.")
        parser.add_argument("--products-since", default=PRODUCTS_SINCE,
                            help="Products sold on or after this date (YYYY-MM-DD). Default: %(default)s.")

    def handle(self, *args, **opts):
        try:
            cs = cs_orders.cs_branch()
        except cs_orders.CsOrderError as exc:
            raise CommandError(str(exc))
        since = (datetime.datetime.strptime(opts["since"], "%Y-%m-%d").date() if opts.get("since")
                 else timezone.localdate())
        since = timezone.make_aware(datetime.datetime.combine(since, datetime.time.min))
        steps = STEPS if opts["step"] == "all" else (opts["step"],)
        try:
            with transaction.atomic():
                for step in steps:
                    self.stdout.write(self.style.MIGRATE_HEADING(step))
                    if step == "drivers":
                        report = shopster_import.import_drivers(shopster_import.read_drivers())
                    elif step == "tiktok":
                        report = shopster_import.import_tiktok(shopster_import.read_tiktok_skus(), cs)
                    elif step == "products":
                        report = shopster_import.import_products(
                            shopster_import.read_sold_product_ids(opts["products_since"]), cs)
                    else:
                        report = shopster_import.import_open_orders(shopster_import.read_open_orders(since), cs)
                    self.print_report(report)
                if not opts["apply"]:
                    raise Rollback
        except Rollback:
            self.stdout.write(self.style.WARNING("Dry run: nothing was saved. Add --apply to write."))
            return
        self.stdout.write(self.style.SUCCESS("Saved."))

    def print_report(self, report):
        for key, values in report.items():
            self.stdout.write(f"  {key}: {len(values)}")
            for value in values[:200]:
                self.stdout.write(f"    {value}")
