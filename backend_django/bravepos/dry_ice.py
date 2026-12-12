"""The one switch for the dry-ice features (2026-12-12):

- "Apply automatically" free-item promotions (``DiscountType.auto_apply``),
- free items printed on the slip and on reprints (``Order.free_items``),
- buying units on stock in (``ProductStockUnit``, ``stock_units``).

Test branches only for now.  BIO HOUSE CS Team is flagged ``is_test`` too but
its till is read-only (no selling, no stock in), so it is left out.  To roll
out to more branches, change this function — every feed, form and API path
asks it and nothing else.
"""


def enabled_for(branch) -> bool:
    return bool(branch is not None and branch.is_test and not branch.is_cs)
