"""Sync branches preview with many branches ticked.

The preview asked the database once per product per branch (~300 queries a
branch), so past ~55 branches the page outran the server's 60-second limit
and never showed its list or Save button.  It now loads each branch's
products once (`catalog.TargetProducts`); these tests hold it to the same
answers the database lookups gave.

Run:
    python manage.py test bravepos.tests.test_sync_preview_speed \
        --settings=bravepos_api.settings_test
"""
from __future__ import annotations

from decimal import Decimal

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from bravepos import catalog
from bravepos.models import Category, Product

from .factories import make_branch


def _add(branch, name, barcode="", price="50", active=True, category=None):
    return Product.objects.create(branch=branch, name=name, barcode=barcode,
                                  price=Decimal(price), active=active, stock=5,
                                  category=category)


def _by_database(source, target):
    """The preview as it was: every lookup asked of the database."""
    out = {"adding": [], "updating": [], "conflicts": [], "already": 0}
    for prod in catalog.source_catalogue(source)[1]:
        _dest, action, changes = catalog.plan_product(target, prod)
        if action == "create":
            out["adding"].append(prod.name)
        elif action == "update":
            out["updating"].append(
                {"name": prod.name, "changes": catalog.describe_changes(changes)})
        elif action == "conflict":
            out["conflicts"].append(prod.name)
        else:
            out["already"] += 1
    on_sale = target.products.filter(active=True)
    out["retiring"] = [p.name for p in catalog.removed_catalogue(source)
                       if catalog.find_product(on_sale, [p.barcode], [p.name]) is not None]
    return out


class SamePreviewTests(TestCase):
    def setUp(self):
        self.source = make_branch(name="BIO HOUSE")
        self.target = make_branch(name="Central Westgate")
        cake = Category.objects.create(branch=self.source, name="Cake")
        S, T = self.source, self.target
        _add(S, "Same Cake", "100", category=cake)
        _add(T, "Same Cake", "100", category=Category.objects.create(branch=T, name="Cake"))
        _add(S, "New Pop", "101")                       # target lacks it
        _add(S, "Pricier Tart", "102", price="65")
        _add(T, "Pricier Tart", "102", price="60")      # update: price
        _add(S, "Matcha Roll", "")                      # no ID: matched by name
        _add(T, "  MATCHA roll", "")                    # ...case and spaces differ in the data
        _add(T, "matcha roll", "")
        _add(S, "Renamed Bun", "103")
        _add(T, "Old Bun Name", "103")                  # matched by ID, renamed
        _add(S, "Twin", "104")
        _add(T, "Twin (old)", "104", active=False)      # a removed copy and...
        _add(T, "Twin", "104")                          # ...the on-sale one wins
        _add(S, "Clash", "105")
        _add(T, "Clash", "999")
        _add(T, "Someone Else", "105")                  # the ID wins over the name
        _add(S, "Retired Cookie", "106", active=False)
        _add(T, "Retired Cookie", "106")                # retire at target
        _add(S, "Gone Muffin", "107", active=False)
        _add(T, "Gone Muffin", "107", active=False)     # already removed there

    def test_same_answer_as_the_database_lookups(self):
        got = catalog.preview(self.source, self.target,
                              removed=catalog.removed_catalogue(self.source))
        want = _by_database(self.source, self.target)
        self.assertEqual({k: got[k] for k in want}, want)
        # And the cases above really were exercised.
        self.assertEqual(got["adding"], ["New Pop"])
        self.assertEqual(got["conflicts"], [])
        self.assertEqual(got["retiring"], ["Retired Cookie"])
        self.assertIn("Pricier Tart", [u["name"] for u in got["updating"]])
        self.assertIn("Renamed Bun", [u["name"] for u in got["updating"]])
        self.assertIn("name Someone Else → Clash",
                      next(u for u in got["updating"] if u["name"] == "Clash")["changes"])
        self.assertEqual(got["product_total"], self.target.products.count())


class QueryCountTests(TestCase):
    def _queries(self, n):
        source, target = make_branch(name=f"Source {n}"), make_branch(name=f"Target {n}")
        for i in range(n):
            _add(source, f"Item {i}", f"S{n}-{i}")
            _add(target, f"Item {i}", f"S{n}-{i}", price="40" if i % 2 else "50")
        ctx = catalog.source_catalogue(source)
        with CaptureQueriesContext(connection) as q:
            catalog.preview(source, target, ctx, removed=[])
        return len(q)

    def test_queries_do_not_grow_with_the_catalogue(self):
        self.assertEqual(self._queries(5), self._queries(60))
