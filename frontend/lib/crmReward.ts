/**
 * What a CRM reward takes off a bill, and how that is written onto the lines.
 *
 * Pure functions with no React or Expo imports, so the arithmetic can be
 * tested on its own (__tests__/crm-reward.test.js). lib/loyalty.ts re-exports
 * them.
 */

/** The parts of a reward (lib/loyalty `LoyaltyReward`) that carry its value. */
export type RewardValue = {
  kind?: "free" | "fixed" | "percent" | "other";
  discount_value?: number | null;
  max_discount_amount?: number | null;
};

const round2 = (n: number) => Math.round(n * 100) / 100;

/**
 * Can this reward be spent on a bill of `orderTotal`?
 *
 * A voucher with no threshold always can — most have none, and `null` here
 * means "no minimum", never zero.
 */
export function meetsMinimum(reward: { min_order_amount?: number | null }, orderTotal: number): boolean {
  return reward.min_order_amount == null || orderTotal >= reward.min_order_amount;
}


/**
 * Baht a reward takes off a bill of `bill` (the bill before any discount).
 * Free-item and unknown rewards take nothing off — a free item is its own line.
 */
export function rewardDiscount(reward: RewardValue | null, bill: number): number {
  if (!reward || bill <= 0) return 0;
  const v = reward.discount_value ?? 0;
  if (v <= 0) return 0;
  if (reward.kind === "fixed") return round2(Math.min(v, bill));
  if (reward.kind === "percent") {
    const off = (bill * Math.min(100, v)) / 100;
    const cap = reward.max_discount_amount;
    return round2(Math.min(bill, cap != null && cap > 0 ? Math.min(off, cap) : off));
  }
  return 0;
}

/**
 * Split `amount` over `grosses` (each line's value) in proportion, with the
 * leftover satang on the last line so the parts add up exactly, and no line
 * taken below zero. The POS only has line discounts, so a bill-level reward is
 * written onto the lines this way — the same as a shop combination.
 */
export function spreadDiscount(grosses: number[], amount: number): number[] {
  const total = grosses.reduce((s, g) => s + Math.max(0, g), 0);
  if (amount <= 0 || total <= 0) return grosses.map(() => 0);
  const take = Math.min(amount, total);
  const out = grosses.map((g) => round2((take * Math.max(0, g)) / total));
  // Satang lost to rounding go on the last line that has room for them.
  let rest = round2(take - out.reduce((s, d) => s + d, 0));
  for (let i = out.length - 1; i >= 0 && Math.abs(rest) > 0.001; i--) {
    const room = round2(Math.max(0, grosses[i]) - out[i]);
    const step = rest > 0 ? Math.min(rest, room) : Math.max(rest, -out[i]);
    out[i] = round2(out[i] + step);
    rest = round2(rest - step);
  }
  return out;
}
