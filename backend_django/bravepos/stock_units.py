"""Buying units on stock in: "2 KG" of Dry-Ice → 8 Piece into stock.

See ``models.ProductStockUnit``.  The conversion factor is always read from
the product here on the server, never taken from the request.
"""
from __future__ import annotations

from decimal import Decimal


class StockUnitError(ValueError):
    """A buying-unit entry that cannot be taken (unknown unit, not a whole
    number of packages).  ``str()`` is shown to staff."""


def to_base(product, unit_id, entry_qty, entry_price=None):
    """Convert ``entry_qty`` of buying unit ``unit_id`` into the product's own
    unit.  Returns ``(qty, price, snapshot)``: ``qty`` (int) and ``price``
    per own unit for the document line, and ``snapshot`` — the
    ``StockDocumentItem.entry_*`` fields.  ``unit_id`` falsy = typed in the
    product's own unit: ``(entry_qty, entry_price, {})`` unchanged."""
    raise NotImplementedError  # filled in by the stock-units work
