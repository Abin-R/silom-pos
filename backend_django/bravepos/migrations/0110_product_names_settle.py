"""Settle product names so 0111 can make them unique per branch.

Before the constraint can exist, every name is put in its stored form (the
same rules as ``catalog.normalize_name``, copied here because a migration must
not change when that function does) and every remaining clash is settled by
renaming all but one row of the group to "<name> (old)", "<name> (old 2)", ….

The row that keeps the name is the one on sale; failing that, the newest.
Nothing is deleted: the renamed rows keep their history and stay where they
were.  When this was written (2026-12-03) prod had 20 such clashes, all at
test branch (TH), each a removed twin of a product on sale there.
"""
import re
import unicodedata
from collections import defaultdict

from django.db import migrations

_INVISIBLE = re.compile("[​‌‍⁠﻿]")
_SPACES = re.compile(r"\s+")
NAME_MAX = 200


def _normalize(name):
    name = unicodedata.normalize("NFC", name or "")
    name = _INVISIBLE.sub("", name)
    return _SPACES.sub(" ", name).strip()


def _free_name(base, taken):
    for n in range(1, 1000):
        suffix = " (old)" if n == 1 else f" (old {n})"
        candidate = base[:NAME_MAX - len(suffix)] + suffix
        if candidate.lower() not in taken:
            return candidate
    raise RuntimeError(f"no free name for {base!r}")


def settle_names(apps, schema_editor):
    Product = apps.get_model("bravepos", "Product")

    rows = list(Product.objects.all().only("id", "branch_id", "name", "active", "created_at"))
    for p in rows:
        clean = _normalize(p.name)
        if clean != p.name:
            p.name = clean
            Product.objects.filter(pk=p.pk).update(name=clean)

    groups = defaultdict(list)
    taken = defaultdict(set)
    for p in rows:
        groups[(p.branch_id, p.name.lower())].append(p)
        taken[p.branch_id].add(p.name.lower())

    for (branch_id, _), members in groups.items():
        if len(members) < 2:
            continue
        # The keeper first: on sale, then newest (rows from before created_at
        # existed sort last).
        members.sort(key=lambda p: (not p.active,
                                    -(p.created_at.timestamp() if p.created_at else 0)))
        for p in members[1:]:
            new_name = _free_name(p.name, taken[branch_id])
            taken[branch_id].add(new_name.lower())
            Product.objects.filter(pk=p.pk).update(name=new_name)


class Migration(migrations.Migration):

    dependencies = [
        ("bravepos", "0109_add_ons"),
    ]

    operations = [
        migrations.RunPython(settle_names, migrations.RunPython.noop),
    ]
