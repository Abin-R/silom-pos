/**
 * Combination and free-item discounts at the till.
 *
 * The POS only has per-line discounts (`CartItem.discount`, in baht), so both
 * kinds are written onto lines:
 *
 * - **Combination** ("Cake AND any drink ≥ 2"): the discount is taken off the
 *   matched items as a set and split across their lines in proportion to price,
 *   with the leftover satang on the last line so the parts add up exactly.
 *   Items beyond the set stay full price. It repeats for every complete set.
 *   Units are matched most-expensive first — the best result for the customer.
 * - **Free item**: choosing the discount on a product adds a separate line of
 *   the free product, linked to the line that earned it — either the preset's
 *   `free_product`, or the one the cashier picked from `free_choices` (stored
 *   on the earning line as `free_pick`). The preset's `free_qty` is per unit
 *   of the earning line: 3 cakes with "1 candle free" earn 3 candles
 *   (`freeQtyFor`). The free line is a reminder in the
 *   cart only: it is kept out of the totals and the receipt, and the order
 *   sends it apart as `free_items`, which the backend only takes out of stock.
 *
 * - **Automatic free item** (`auto_apply`, "Apply automatically"): a free-item
 *   preset with a fixed product that the till adds by itself, `free_qty` per
 *   unit of every qualifying line, right after that line. It never takes the
 *   line's discount slot (`discount_type_id`), so a shop promotion can still
 *   go on the same line — dry ice with a frozen cake that is also 10% off. It
 *   is never offered in the line's dropdown.
 *
 * Two bill-level rules apply to every kind of promotion:
 *
 * - **Minimum order**: offered, and kept, only while the bill before any
 *   discount is at least `min_order_amount`.
 * - **Maximum discount**: everything one promotion takes off the bill is
 *   capped at `max_discount`, shared across its lines in proportion.
 *
 * `reconcileDiscounts` recomputes all of it from scratch and is run after
 * every cart change, so a discount never outlives its reason: remove the
 * drink and the cake's share of the combination goes too; remove the cake and
 * its free item goes with it; drop below the minimum and the promotion comes
 * off.
 *
 * Pure functions, no React — so the arithmetic can be checked on its own.
 */

export type DiscountPreset = {
  id: string;
  name: string;
  kind: "percent" | "fixed" | "free";
  value: number;
  applies_to?: "all" | "products" | "categories" | "combo";
  all_products: boolean;
  product_ids: string[];
  /** Combination rows: every row together (`match` "all") or any one ("any"). */
  conditions?: { product_ids: string[]; min_qty: number }[];
  match?: "all" | "any";
  /** Bill total before discounts the promotion needs; null = none. */
  min_order_amount?: number | null;
  /** Most the promotion can take off one bill; null = no cap. */
  max_discount?: number | null;
  free_product?: { id: string; name: string; price: number } | null;
  /** A free item from a category: the products the cashier picks from. */
  free_choices?: { id: string; name: string; price: number }[];
  free_category_name?: string;
  free_qty?: number;
  /** "Apply automatically": the till adds the free item by itself (`isAuto`). */
  auto_apply?: boolean;
  /** Promotion details shown under the dropdown entry. */
  code?: string;
  start_date?: string | null; // YYYY-MM-DD, inclusive
  end_date?: string | null;
  summary?: string;
};

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** "2026-09-30" → "30 Sep 2026", without relying on Intl (thin on Hermes). */
export function shortDate(iso: string): string {
  const [y, m, d] = iso.split("-").map(Number);
  return y && m && d ? `${d} ${MONTHS[m - 1]} ${y}` : iso;
}

/**
 * "PR-0003 · Choc chip + Drinks ×2 · 1 Sep – 30 Sep 2026": the promotion's
 * ID, what the customer buys, and when it runs. `until`/`from` are the
 * translated words for a one-sided period.
 */
export function presetDetails(
  p: DiscountPreset,
  words: { until: string; from: string; minBill: string; maxOff: string },
): string {
  let when = "";
  if (p.start_date && p.end_date) when = `${shortDate(p.start_date)} – ${shortDate(p.end_date)}`;
  else if (p.end_date) when = `${words.until} ${shortDate(p.end_date)}`;
  else if (p.start_date) when = `${words.from} ${shortDate(p.start_date)}`;
  const baht = (n: number) => `฿${n % 1 === 0 ? n : n.toFixed(2)}`;
  return [
    p.code,
    p.summary,
    p.min_order_amount ? `${words.minBill} ${baht(p.min_order_amount)}` : "",
    p.max_discount ? `${words.maxOff} ${baht(p.max_discount)}` : "",
    when,
  ]
    .filter(Boolean)
    .join(" · ");
}

/** The bill before any discount — what a minimum order is checked against. */
export function billBeforeDiscounts(lines: DiscountLine[]): number {
  return lines
    .filter((l) => !l.free_of)
    // Add-ons are on the bill, so they count toward a minimum order.  (The
    // sum lib/addOns `lineGross` makes, inlined: the node tests load this
    // file on its own and cannot follow an extensionless import.)
    .reduce(
      (s, l) => s + (l.price + (l.add_ons || []).reduce((a, x) => a + x.price * x.qty, 0)) * l.qty,
      0,
    );
}

/** Does the bill reach `p`'s minimum order (if it has one)? */
export const meetsMinimum = (p: DiscountPreset, bill: number) =>
  !p.min_order_amount || bill + 1e-9 >= p.min_order_amount;

export type DiscountLine = {
  product_id: string;
  name: string;
  price: number;
  qty: number;
  discount?: number;
  discount_type_id?: string;
  discount_label?: string;
  discount_reason?: string;
  /** Set on a free-item line: the real product, since `product_id` is a key. */
  real_product_id?: string;
  /** Set on a line with add-ons (lib/addOns): the real product, since `product_id` is a key. */
  base_product_id?: string;
  /** The line's add-ons (lib/addOns AddOnPick). Promotions discount the product price only. */
  add_ons?: { price: number; qty: number }[];
  /** Set on a free-item line: the `product_id` of the line that earned it. */
  free_of?: string;
  /** A free item given by a promotion — kept off the bill, stock only. */
  is_free?: boolean;
  /** On the earning line: the product picked from the preset's `free_choices`. */
  free_pick?: string;
  /** A free-item line the till added by itself, from an `isAuto` preset. */
  auto?: boolean;
  /**
   * On an earning line: the automatic promotions (preset ids) the customer
   * said no to for this line. Absent or empty — every one applies.
   */
  auto_off?: string[];
  /**
   * How the promotion applied, in words — "combination (all of these) ·
   * 2 sets · capped at ฿100". Stored on the bill line for audit.
   */
  discount_logic?: string;
};

export const isCombo = (p: DiscountPreset | undefined) =>
  !!p && p.applies_to === "combo" && !!p.conditions?.length;

export const isFree = (p: DiscountPreset | undefined) =>
  !!p && p.kind === "free" && (!!p.free_product || !!p.free_choices?.length);

/** Added by the till itself, on no line's slot — never picked by the cashier. */
export const isAuto = (p: DiscountPreset | undefined) =>
  isFree(p) && !!p!.auto_apply && !!p!.free_product;

/** Does the cashier pick the free product (from a category)? */
export const picksFree = (p: DiscountPreset | undefined) =>
  isFree(p) && !p!.free_product;

/** The product `l` earns free under `p`: fixed, or the cashier's pick. */
export function freeProductFor(p: DiscountPreset, l: { free_pick?: string }) {
  return p.free_product || p.free_choices?.find((c) => c.id === l.free_pick) || null;
}

/** A free-item line: a reminder in the cart, never part of the bill. */
export const isFreeLine = (l: DiscountLine) => !!l.free_of;

/** Pieces a free-item preset gives on a line of `lineQty` units: `free_qty`
 *  per unit, so the free items keep step with what was bought. */
export const freeQtyFor = (p: DiscountPreset, lineQty: number) =>
  Math.max(1, p.free_qty || 1) * Math.max(1, Math.floor(lineQty) || 1);

const round2 = (n: number) => Math.round(n * 100) / 100;

export const freeLineKey = (presetId: string, triggerPid: string) =>
  `free:${presetId}:${triggerPid}`;

export const autoLineKey = (presetId: string, triggerPid: string) =>
  `auto:${presetId}:${triggerPid}`;


/**
 * May this line's units be used by `combo`? Lines already carrying a
 * different discount are left alone — one discount per line.
 */
function eligible(l: DiscountLine, comboId: string) {
  if (isFreeLine(l)) return false;
  if (l.discount_type_id === comboId) return true;
  return !l.discount_type_id && !(l.discount && l.discount > 0);
}

/**
 * Match `combo` against the cart. Returns the baht discount per line
 * `product_id` and how many complete sets were found.
 */
export function matchCombo(
  lines: DiscountLine[],
  combo: DiscountPreset,
): { perLine: Map<string, number>; sets: number } {
  const perLine = new Map<string, number>();
  const rows = combo.conditions || [];
  if (!rows.length) return { perLine, sets: 0 };

  // Keyed by line (`product_id`), matched on the real product: one product
  // can sit on several lines when they carry different add-ons.
  const avail = new Map<string, { price: number; left: number; pid: string }>();
  for (const l of lines) {
    if (eligible(l, combo.id) && l.qty > 0)
      avail.set(l.product_id, { price: l.price, left: l.qty, pid: l.base_product_id || l.product_id });
  }

  // Fill one row from what is left, most expensive units first, into `take`.
  // Returns false (leaving `take` untouched) when the row can't be met.
  const fill = (row: { product_ids: string[]; min_qty: number }, take: Map<string, number>) => {
    let need = Math.max(1, row.min_qty || 1);
    const got = new Map<string, number>();
    const candidates = [...avail.keys()]
      .filter((key) => row.product_ids.includes(avail.get(key)!.pid))
      .sort((a, b) => avail.get(b)!.price - avail.get(a)!.price);
    for (const pid of candidates) {
      if (need === 0) break;
      const free = avail.get(pid)!.left - (take.get(pid) || 0) - (got.get(pid) || 0);
      const n = Math.min(free, need);
      if (n > 0) {
        got.set(pid, (got.get(pid) || 0) + n);
        need -= n;
      }
    }
    if (need > 0) return false;
    for (const [pid, n] of got) take.set(pid, (take.get(pid) || 0) + n);
    return true;
  };

  const any = combo.match === "any";
  let sets = 0;
  // A generous ceiling rather than `while (true)`: a set always consumes at
  // least one unit, so this is never the limit in practice.
  for (let guard = 0; guard < 1000; guard++) {
    const take = new Map<string, number>();
    // AND: every row, into one set. OR: the first row that can still be met
    // is a set on its own.
    const ok = any ? rows.some((row) => fill(row, take)) : rows.every((row) => fill(row, take));
    if (!ok) break;

    sets++;
    const parts = [...take.entries()].map(([pid, n]) => ({
      pid,
      value: avail.get(pid)!.price * n,
    }));
    const setValue = parts.reduce((s, p) => s + p.value, 0);
    const setDiscount = round2(
      combo.kind === "percent"
        ? (setValue * Math.min(100, combo.value)) / 100
        : Math.min(setValue, combo.value),
    );
    // Pro-rata by price; the last part takes the rounding remainder.
    let given = 0;
    parts.forEach((p, i) => {
      const share =
        i === parts.length - 1
          ? round2(setDiscount - given)
          : setValue > 0
            ? round2((setDiscount * p.value) / setValue)
            : 0;
      given = round2(given + share);
      perLine.set(p.pid, round2((perLine.get(p.pid) || 0) + share));
    });
    for (const [pid, n] of take) avail.get(pid)!.left -= n;
  }
  return { perLine, sets };
}

/** Recompute every combination and free item in the cart. */
export function reconcileDiscounts<T extends DiscountLine>(
  cart: T[],
  presets: DiscountPreset[] | null,
): T[] {
  if (!presets) return cart;
  const byId = new Map(presets.map((p) => [p.id, p]));
  // An automatic promotion never sits in a line's slot. A cart from before it
  // was made automatic may still carry it there: the line is cleared, and the
  // free item it earned comes back below as an automatic one.
  let lines = cart.map((l) =>
    !isFreeLine(l) && l.discount_type_id && isAuto(byId.get(l.discount_type_id))
      ? {
          ...l,
          discount: undefined,
          discount_type_id: undefined,
          discount_label: undefined,
          discount_reason: undefined,
        }
      : { ...l },
  );

  // ── Minimum order ────────────────────────────────────────────────
  // A promotion whose minimum the bill no longer reaches comes off. Its free
  // item then goes below, with the discount that earned it.
  const bill = billBeforeDiscounts(lines);
  lines = lines.map((l) => {
    const p = l.discount_type_id ? byId.get(l.discount_type_id) : undefined;
    if (!p || isFreeLine(l) || meetsMinimum(p, bill)) return l;
    return {
      ...l,
      discount: undefined,
      discount_type_id: undefined,
      discount_label: undefined,
      discount_reason: undefined,
    };
  });

  // ── One-product presets ──────────────────────────────────────────
  // Recomputed from the preset, not kept from when it was picked: a quantity
  // change moves a percentage with it, and an amount trimmed by the cap below
  // comes back if the other lines sharing the cap go.
  lines = lines.map((l) => {
    const p = l.discount_type_id ? byId.get(l.discount_type_id) : undefined;
    if (!p || isFreeLine(l) || isCombo(p) || isFree(p)) return l;
    const gross = l.price * l.qty;
    const d = round2(
      p.kind === "percent" ? (gross * Math.min(100, p.value)) / 100 : Math.min(gross, p.value),
    );
    return { ...l, discount: d > 0 ? d : undefined, discount_label: p.name };
  });

  // ── Free items ───────────────────────────────────────────────────
  // What should exist: one free line per line carrying a free-item preset.
  const wanted = new Map<string, T>();
  for (const l of lines) {
    if (isFreeLine(l) || !l.discount_type_id) continue;
    const p = byId.get(l.discount_type_id);
    if (!isFree(p)) continue;
    const fp = freeProductFor(p!, l);
    if (!fp) continue; // a category preset whose pick has gone from the feed
    const qty = freeQtyFor(p!, l.qty);
    wanted.set(freeLineKey(p!.id, l.product_id), {
      product_id: freeLineKey(p!.id, l.product_id),
      real_product_id: fp.id,
      free_of: l.product_id,
      name: fp.name,
      price: fp.price,
      qty,
      discount: round2(fp.price * qty),
      discount_type_id: p!.id,
      discount_label: p!.name,
      is_free: true,
    } as T);
  }
  // Drop free lines whose reason has gone; refresh and keep the rest in place.
  lines = lines
    .filter((l) => !isFreeLine(l) || wanted.has(l.product_id))
    .map((l) => (isFreeLine(l) ? { ...l, ...wanted.get(l.product_id)! } : l));
  for (const [key, line] of wanted) {
    if (!lines.some((l) => l.product_id === key)) lines.push(line);
  }

  // ── Automatic free items ─────────────────────────────────────────
  // Rebuilt from scratch every time, each right after the line that earns
  // it: one per automatic promotion the line's product qualifies for, unless
  // the line declines it (`auto_off`). The earning line itself is left as it
  // is — its slot stays free.
  const autos = presets.filter(isAuto);
  lines = lines.filter((l) => !l.auto);
  if (autos.length) {
    const out: T[] = [];
    for (const l of lines) {
      out.push(l);
      if (isFreeLine(l)) continue;
      const pid = l.base_product_id || l.product_id;
      for (const p of autos) {
        if (!(p.all_products || p.product_ids.includes(pid)) || !meetsMinimum(p, bill)) continue;
        if (l.auto_off?.includes(p.id)) continue; // the customer said no
        const fp = p.free_product!;
        const qty = freeQtyFor(p, l.qty);
        out.push({
          product_id: autoLineKey(p.id, l.product_id),
          real_product_id: fp.id,
          free_of: l.product_id,
          name: fp.name,
          price: fp.price,
          qty,
          discount: round2(fp.price * qty),
          discount_type_id: p.id,
          discount_label: p.name,
          is_free: true,
          auto: true,
        } as T);
      }
    }
    lines = out;
  }

  // ── Combinations ─────────────────────────────────────────────────
  // An id the feed no longer knows (deleted since it was applied) keeps its
  // amount: the till can't tell a retired combination from a retired
  // one-product preset, and the modal treats the latter the same way.
  const comboIds = new Set(
    lines
      .filter((l) => !isFreeLine(l) && l.discount_type_id)
      .map((l) => l.discount_type_id!)
      .filter((id) => isCombo(byId.get(id))),
  );
  const setsBy = new Map<string, number>();
  for (const id of comboIds) {
    const combo = byId.get(id)!;
    const { perLine, sets } = matchCombo(lines, combo);
    setsBy.set(id, sets);
    lines = lines.map((l) => {
      if (!eligible(l, id)) return l;
      const d = perLine.get(l.product_id) || 0;
      if (d > 0) {
        return {
          ...l,
          discount: d,
          discount_type_id: id,
          discount_label: combo.name,
          discount_reason: undefined,
        };
      }
      if (l.discount_type_id === id) {
        return {
          ...l,
          discount: undefined,
          discount_type_id: undefined,
          discount_label: undefined,
          discount_reason: undefined,
        };
      }
      return l;
    });
  }

  // ── Maximum discount ─────────────────────────────────────────────
  // Everything one promotion takes off the bill, capped and shared across its
  // lines in proportion; the last line takes the rounding remainder.
  const capped = new Set<string>();
  for (const p of presets) {
    if (!p.max_discount || isFree(p)) continue;
    const idx = lines
      .map((l, i) => (l.discount_type_id === p.id && !isFreeLine(l) && (l.discount || 0) > 0 ? i : -1))
      .filter((i) => i >= 0);
    const total = idx.reduce((s, i) => s + (lines[i].discount || 0), 0);
    if (total <= p.max_discount + 1e-9) continue;
    capped.add(p.id);
    const cap = p.max_discount;
    let given = 0;
    idx.forEach((i, k) => {
      const share =
        k === idx.length - 1
          ? round2(cap - given)
          : round2((cap * (lines[i].discount || 0)) / total);
      given = round2(given + share);
      lines[i] = { ...lines[i], discount: share };
    });
  }

  // ── What applied, in words (stored on the bill for audit) ────────
  const baht = (n: number) => `฿${n % 1 === 0 ? n : n.toFixed(2)}`;
  const names = new Map(lines.map((l) => [l.product_id, l.name]));
  return lines.map((l) => {
    const p = l.discount_type_id ? byId.get(l.discount_type_id) : undefined;
    if (!p) {
      const handTyped = l.discount_type_id && (l.discount || 0) > 0;
      return { ...l, discount_logic: handTyped ? "hand-entered discount" : undefined };
    }
    const parts: string[] = [];
    if (isFreeLine(l)) {
      parts.push(`${l.auto ? "auto " : ""}free item with ${names.get(l.free_of!) || "a product"}`);
    } else if (isFree(p)) {
      parts.push(`earned free ${freeProductFor(p, l)?.name || "item"} ×${freeQtyFor(p, l.qty)}`);
    } else {
      const v = p.kind === "percent" ? `${p.value}% off` : `${baht(p.value)} off`;
      if (isCombo(p)) {
        const n = setsBy.get(p.id) || 0;
        parts.push(
          `combination (${p.match === "any" ? "any one of these" : "all of these"})`,
          `${v} per set`,
          `${n} set${n === 1 ? "" : "s"}`,
        );
      } else {
        parts.push(`one product`, v);
      }
    }
    if (p.min_order_amount) parts.push(`bill ≥ ${baht(p.min_order_amount)}`);
    if (capped.has(p.id)) parts.push(`capped at ${baht(p.max_discount!)} per bill`);
    return { ...l, discount_logic: parts.join(" · ") };
  });
}

/** How many complete sets of `combo` the cart holds, counting `pid`'s line as free to use. */
export function comboSetsWith(
  lines: DiscountLine[],
  combo: DiscountPreset,
  pid: string,
): number {
  const probe = lines.map((l) =>
    l.product_id === pid
      ? { ...l, discount: undefined, discount_type_id: undefined }
      : l,
  );
  return matchCombo(probe, combo).sets;
}
