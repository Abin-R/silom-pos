"""Buying units on the stock screens: "2 KG" of Dry-Ice → 8 Piece.

Stock in and stock out take a quantity (and price) per buying unit; adjust,
check stock and the periodic stock check take a *count* in one (3 KG on the
shelf = 12 Piece).  Whole packages only everywhere — a part-used bag is
counted in the product's own unit.  See ``models.ProductStockUnit``.  The conversion factor is always read from
the product here on the server, never taken from the request.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENT = Decimal('0.01')


class StockUnitError(ValueError):
    """A buying-unit entry that cannot be taken (unknown unit, not a whole
    number of packages).  ``str()`` is shown to staff."""


def _as_decimal(value):
    if value is None or value == '':
        return None
    if isinstance(value, Decimal):
        return value
    try:
        out = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise StockUnitError(f'"{value}" is not a number')
    if not out.is_finite():
        raise StockUnitError(f'"{value}" is not a number')
    return out


def _rows(product):
    """The product's buying-unit rows (uses the prefetch cache when there)."""
    return list(product.stock_units.all())


def _unit_label(unit_id):
    from .models import Unit
    try:
        unit = Unit.objects.filter(pk=unit_id).first()
    except Exception:  # not a UUID — the query is never run
        unit = None
    return unit.name if unit is not None else 'That unit'


def _own_unit(product):
    return product.unit.name if product.unit_id else "the product's own unit"


def to_base(product, unit_id, entry_qty, entry_price=None, count=False):
    """Convert ``entry_qty`` of buying unit ``unit_id`` into the product's own
    unit.  Returns ``(qty, price, snapshot)``: ``qty`` (int) and ``price``
    per own unit for the document line, and ``snapshot`` — the
    ``StockDocumentItem.entry_*`` fields.  ``unit_id`` falsy = typed in the
    product's own unit: ``(entry_qty, entry_price, {})`` unchanged.

    ``count``: ``entry_qty`` is what is on the shelf (adjust, check stock,
    periodic check), so 0 packages is a valid answer; a quantity moved
    (stock in / out) is 1 or more."""
    if not unit_id:
        return entry_qty, entry_price, {}
    want = str(unit_id).strip()
    row = next((r for r in _rows(product) if str(r.unit_id) == want), None)
    if row is None:
        raise StockUnitError(f'{_unit_label(want)} is not a buying unit of {product.name}')
    unit_name = row.unit.name
    qty = _as_decimal(entry_qty)
    least = 0 if count else 1
    if qty is None or qty < least or qty != qty.to_integral_value():
        if count:
            raise StockUnitError(f'Enter whole {unit_name} packages (0, 1, 2) — '
                                 f'count a part-used one in {_own_unit(product)}')
        raise StockUnitError(f'Enter whole {unit_name} packages (1, 2, 3)')
    qty = int(qty)
    price = _as_decimal(entry_price)
    own_price = None
    if price is not None:
        own_price = (price / row.factor).quantize(CENT, rounding=ROUND_HALF_UP)
    snapshot = {
        'entry_unit': unit_name,
        'entry_qty': Decimal(qty),
        'entry_factor': row.factor,
        'entry_price': price,
    }
    return qty * row.factor, own_price, snapshot


def buy_units(product):
    """``[{unit_id, unit, factor}]`` — what a stock-in form offers besides the
    product's own unit, smallest package first."""
    return [
        {'unit_id': str(r.unit_id), 'unit': r.unit.name, 'factor': r.factor}
        for r in sorted(_rows(product), key=lambda r: (r.factor, r.unit.name))
    ]


def _fmt(value):
    d = Decimal(str(value))
    if d == d.to_integral_value():
        return str(int(d))
    return f'{d.normalize():f}'


def entry_text(entry_unit, entry_qty, qty, own_unit=''):
    """``"2 KG (= 8 Piece)"`` for a line entered in a buying unit; ``""`` for
    a line typed in the product's own unit (no ``entry_unit``)."""
    if not entry_unit:
        return ''
    own = f' {own_unit}' if own_unit else ''
    return f'{_fmt(entry_qty or 0)} {entry_unit} (= {_fmt(qty or 0)}{own})'


def item_entry_text(item, counted=False):
    """``entry_text`` for a ``StockDocumentItem``, naming the product's
    current own unit.  ``counted`` (adjust / check lines): the figure in the
    own unit is the count, ``reconcile_qty``, not the line's ``qty``."""
    if not item.entry_unit:
        return ''
    product = item.product if item.product_id else None
    unit = product.unit.name if product is not None and product.unit_id else ''
    return entry_text(item.entry_unit, item.entry_qty,
                      item.reconcile_qty if counted else item.qty, unit)


def unit_id_for(product, entry_unit):
    """The id of ``product``'s buying unit named ``entry_unit`` (a saved
    line's snapshot), or ``""`` when it has none by that name any more —
    for re-opening a saved count in the unit it was typed in."""
    if not entry_unit or product is None:
        return ''
    row = next((r for r in _rows(product) if r.unit.name == entry_unit), None)
    return str(row.unit_id) if row is not None else ''


def replace(product, pairs):
    """Make ``product``'s buying units exactly ``pairs`` — ``[(unit, factor)]``,
    already validated.  Row by row rather than delete-and-recreate, so the
    audit log shows what actually changed.  Returns True if anything did."""
    from .models import ProductStockUnit
    want = {}
    for unit, factor in pairs:
        want[unit.pk] = (unit, int(factor))
    changed = False
    for row in list(ProductStockUnit.objects.filter(product=product)):
        hit = want.pop(row.unit_id, None)
        if hit is None:
            row.delete()
            changed = True
        elif row.factor != hit[1]:
            row.factor = hit[1]
            row.save(update_fields=['factor', 'updated_at'])
            changed = True
    for unit, factor in want.values():
        ProductStockUnit.objects.create(product=product, unit=unit, factor=factor)
        changed = True
    if changed and hasattr(product, '_prefetched_objects_cache'):
        product._prefetched_objects_cache.pop('stock_units', None)
    return changed
