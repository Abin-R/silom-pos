// Add-ons (backoffice → Add-ons / Add-on categories): priced extras chosen on
// a product line, e.g. a "Congrats!" sign on a cake.
//
// A line's own `price` stays the product's price; its add-ons ride alongside
// in `add_ons`, each with a qty *per unit* of the line. So everything that
// prices a line uses `lineGross` — (price + add-ons per unit) × qty — never
// `price * qty`.
//
// Line identity: the cart keys lines by `product_id`. A line with add-ons gets
// a made-up `product_id` built from the product and its picks (the same trick
// free-item lines use), with the real product in `base_product_id`. Tapping
// the same cake with the same picks merges into one line; different picks get
// their own line. `toOrderItem` maps the key back before the order POST, and
// the backend saves each add-on as its own line under the product.

export type AddOn = { id: string; name: string; name_th?: string; price: number };

export type AddOnCategory = {
  id: string;
  name: string;
  name_th?: string;
  /** 0 = optional. */
  min_select: number;
  /** 0 = no limit. */
  max_select: number;
  add_ons: AddOn[];
  product_ids: string[];
};

/** One add-on on a line; `qty` is per unit of the line. */
export type AddOnPick = { add_on_id: string; name: string; price: number; qty: number };

export type AddOnLine = {
  product_id: string;
  price: number;
  qty: number;
  base_product_id?: string;
  add_ons?: AddOnPick[];
};

/** The feed as it comes off the wire: prices are decimal strings. */
export function parseAddOnFeed(raw: unknown): AddOnCategory[] {
  const list = (raw as { add_on_categories?: unknown })?.add_on_categories;
  if (!Array.isArray(list)) return [];
  return list.map((c: any) => ({
    id: String(c.id),
    name: String(c.name || ""),
    name_th: c.name_th || undefined,
    min_select: Number(c.min_select) || 0,
    max_select: Number(c.max_select) || 0,
    add_ons: (Array.isArray(c.add_ons) ? c.add_ons : []).map((a: any) => ({
      id: String(a.id),
      name: String(a.name || ""),
      name_th: a.name_th || undefined,
      price: Number(a.price) || 0,
    })),
    product_ids: (Array.isArray(c.product_ids) ? c.product_ids : []).map(String),
  }));
}

/** product id → the add-on categories offered on it, in feed order. */
export function categoriesByProduct(cats: AddOnCategory[]): Map<string, AddOnCategory[]> {
  const map = new Map<string, AddOnCategory[]>();
  for (const c of cats) {
    for (const pid of c.product_ids) {
      const list = map.get(pid);
      if (list) list.push(c);
      else map.set(pid, [c]);
    }
  }
  return map;
}

/** The real product of a line, whether or not it carries add-ons. */
export const baseProductId = (l: { product_id: string; base_product_id?: string }) =>
  l.base_product_id || l.product_id;

/** Add-on money for one unit of the line. */
export const addOnUnit = (l: { add_ons?: AddOnPick[] }) =>
  (l.add_ons || []).reduce((s, a) => s + a.price * a.qty, 0);

/** What the line costs before any discount. */
export const lineGross = (l: { price: number; qty: number; add_ons?: AddOnPick[] }) =>
  (l.price + addOnUnit(l)) * l.qty;

/** Only the picks with a qty, in a stable order. */
export function cleanPicks(picks: AddOnPick[]): AddOnPick[] {
  return picks
    .filter((p) => p.qty > 0)
    .sort((a, b) => (a.add_on_id < b.add_on_id ? -1 : a.add_on_id > b.add_on_id ? 1 : 0));
}

/** The cart key for `productId` with `picks`: the product id itself when there are none. */
export function lineKey(productId: string, picks: AddOnPick[]): string {
  const clean = cleanPicks(picks);
  if (!clean.length) return productId;
  return `${productId}+${clean.map((p) => `${p.add_on_id}x${p.qty}`).join(",")}`;
}

/** Units picked in `cat`. */
export const pickedIn = (cat: AddOnCategory, picks: AddOnPick[]) =>
  picks.reduce((s, p) => (cat.add_ons.some((a) => a.id === p.add_on_id) ? s + p.qty : s), 0);

/** The first category whose minimum is not met, or undefined when all are. */
export const unmetCategory = (cats: AddOnCategory[], picks: AddOnPick[]) =>
  cats.find((c) => c.min_select > 0 && pickedIn(c, picks) < c.min_select);

/** Can one more of `addOnId` be picked in `cat`? */
export const canAddIn = (cat: AddOnCategory, picks: AddOnPick[]) =>
  !cat.max_select || pickedIn(cat, picks) < cat.max_select;

/** A cart line as the order POST wants it: the real product, add-ons only when there are some. */
export function toOrderItem<T extends AddOnLine>(line: T) {
  const { base_product_id, add_ons, ...rest } = line;
  return {
    ...rest,
    product_id: base_product_id || line.product_id,
    ...(add_ons && add_ons.length
      ? { add_ons: add_ons.map((a) => ({ add_on_id: a.add_on_id, name: a.name, price: a.price, qty: a.qty })) }
      : {}),
  };
}

/** A line's add-ons as slip rows: qty for the whole line, flagged to print indented. */
export function addOnSlipLines(line: { qty: number; add_ons?: AddOnPick[] }) {
  return (line.add_ons || []).map((a) => ({
    name: a.name,
    qty: a.qty * line.qty,
    price: a.price,
    addon: true as const,
  }));
}
