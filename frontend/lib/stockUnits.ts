// Buying units on the stock screens (test branches, 2026-12): Dry-Ice is
// stocked in Piece and bought in KG, 1 KG = 4 Piece.  The product list sends a
// product's `buy_units`; a stock in / out line may be typed in one of them,
// and an adjust / check count too (3 KG on the shelf = 12 Piece) — whole
// packages only.  The server converts with its own factor
// (bravepos/stock_units.py) — these helpers only drive the form.

export type BuyUnit = { unit_id: string; unit: string; factor: number };

/** The factor of `unitId` among `units`, or 0 for the product's own unit. */
export function unitFactor(units: BuyUnit[] | undefined, unitId?: string): number {
  if (!unitId || !units) return 0;
  const u = units.find((x) => x.unit_id === unitId);
  return u ? Number(u.factor) || 0 : 0;
}

/** The unit after `current` when the line's unit chip is tapped:
 *  own unit → each buying unit in turn → own unit. */
export function nextUnitId(units: BuyUnit[] | undefined, current?: string): string {
  const ids = ["", ...(units || []).map((u) => u.unit_id)];
  const at = ids.indexOf(current || "");
  return ids[(at + 1) % ids.length];
}

/** A whole number of packages, 1 or more ("2", not "1.5" or "0"). */
export function isWholePackages(value: string): boolean {
  const v = String(value ?? "").trim();
  return /^\d+(\.0*)?$/.test(v) && parseFloat(v) >= 1;
}

/** A whole count of packages, 0 or more — what is on the shelf ("0", "3"). */
export function isWholeCount(value: string): boolean {
  return /^\d+(\.0*)?$/.test(String(value ?? "").trim());
}

/** The id of the buying unit named `name` (a saved line's `entry_unit`),
 *  or "" when the product has none by that name any more. */
export function unitIdByName(units: BuyUnit[] | undefined, name?: string | null): string {
  if (!name || !units) return "";
  return units.find((u) => u.unit === name)?.unit_id || "";
}

/** The price typed per one unit, moved to another unit: ฿50 a Piece is ฿200
 *  a KG.  Factors of 0 mean the product's own unit (1). */
export function rescalePrice(price: string, fromFactor: number, toFactor: number): string {
  const p = parseFloat(price);
  if (isNaN(p)) return price;
  const v = (p / (fromFactor || 1)) * (toFactor || 1);
  return String(Math.round(v * 100) / 100);
}

/** A quantity moved to a buying unit: part packages are dropped. */
export function wholeQty(qty: string): string {
  const q = parseFloat(qty);
  return isNaN(q) || q <= 0 ? "0" : String(Math.floor(q));
}

const fmt = (n: number) => String(Math.round(n * 100) / 100);

/** "= 8 Piece" beside a quantity typed in a buying unit. */
export function convertedLabel(qty: string, factor: number, ownUnit?: string): string {
  const q = (parseFloat(qty) || 0) * factor;
  return `= ${fmt(q)}${ownUnit ? ` ${ownUnit}` : ""}`;
}

/** "2 KG (= 8 Piece)" for a saved line entered in a buying unit, "" for one
 *  typed in the product's own unit. */
export function entryText(
  entryUnit: string | undefined | null,
  entryQty: number | string | null | undefined,
  qty: number | string | null | undefined,
  ownUnit?: string,
): string {
  if (!entryUnit) return "";
  return `${fmt(Number(entryQty) || 0)} ${entryUnit} (= ${fmt(Number(qty) || 0)}${ownUnit ? ` ${ownUnit}` : ""})`;
}
