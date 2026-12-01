/**
 * CRM loyalty at the till — points and rewards for the customer on the bill.
 *
 * The app never talks to crm.rollingpinn.com. Its API key can read and write
 * any member at any branch, and this repo (and the APK built from it) are
 * public, so the key lives on the server: the till asks `POST /api/crm/member`
 * and the backend makes the call. See backend_django/bravepos/loyalty.py.
 *
 * Two rules shape everything below:
 *
 *  1. **Loyalty is decoration.** It must never be able to stop a sale. A
 *     branch outside the rollout, a customer with no phone number, a CRM that
 *     is down — all of them end with the cart looking exactly as it did before
 *     this existed, and the cashier rings the bill up as normal.
 *
 *  1a. **A branch outside the rollout makes no request at all.** The flag is
 *     read once from the branch feed and the lookup is skipped entirely — not
 *     sent and declined. Every branch but the one being trialled must be
 *     byte-for-byte the till it was, including its network traffic. The read
 *     fails closed: a branch feed that doesn't answer means no loyalty.
 *
 *  2. **A toggle that does nothing is worse than no toggle.** A voucher the
 *     customer is still holding can only be redeemed by them, on their own
 *     phone; sending its id with an order is ignored *silently* by the CRM.
 *     So the backend marks each reward `redeemable` and only those get a
 *     control — the rest are shown as information.
 *
 * One reward per bill, and it goes on the bill (2026-12-01): a baht or per-cent
 * reward is taken off the total (`rewardDiscount`, spread over the lines by
 * `spreadDiscount`), and a free-item reward puts the product the cashier picks
 * in the cart at no charge. The CRM also confirms the voucher when the sale is
 * filed. A reward and a shop promotion never share a bill — pos.tsx enforces
 * that.
 *
 * The panel is a summary and stays one. "How many points do I have?" is
 * answered by `openViewer`, which asks the backend for a short-lived link and
 * hands the customer the CRM's own page in the device's browser — rather than
 * by growing a second copy of that page inside the cart.
 */
import { useCallback, useEffect, useRef, useState } from "react";
import * as WebBrowser from "expo-web-browser";
import { apiFetch, safeJson } from "./api";
import { C } from "./theme";
import { whileAway } from "./appLock";

export { billAfterReward, rewardDiscount, spreadDiscount } from "./crmReward";

export type LoyaltyReward = {
  id: number;
  title: string;
  detail: string;
  /** False for a voucher the customer is still holding — display only. */
  redeemable: boolean;
  /** The five minutes after the customer redeemed it. A badge, not a deadline. */
  in_redemption_window: boolean;
  expires_at: string | null;
  /**
   * The bill has to reach this before the voucher can be spent on it. Null —
   * which is most of them — means no threshold at all, and must never be read
   * as zero.
   *
   * The CRM enforces this itself, and its way of refusing is to drop the
   * voucher id off the order without a word. So the till checks first: a
   * cashier who is allowed to tick one under the threshold hands the reward
   * over and only finds out later that nothing recorded it.
   */
  min_order_amount: number | null;
  /**
   * What the reward is worth. "free": a free item named only in the title, so
   * the cashier picks the product. "fixed": `discount_value` baht off.
   * "percent": `discount_value` per cent off, at most `max_discount_amount`.
   * "other": something the till does not understand — it changes no price.
   * Absent from a backend older than 2026-12-01, which reads as "other".
   */
  kind?: "free" | "fixed" | "percent" | "other";
  discount_value?: number | null;
  max_discount_amount?: number | null;
};

/** The product a free-item reward is taken as. */
export type FreePick = { id: string; name: string; price: number };

export type LoyaltyMember = {
  id: number;
  name: string;
  /** Decimal strings, straight from the CRM. Rendered, never calculated with. */
  points_balance: string;
  total_spent: string;
  order_count: number;
  tier: string;
};

/**
 * `off` covers every ordinary reason there is nothing to show — no customer
 * on the bill, the branch is not in the rollout, the customer has no phone
 * number — so the cart has one state to check and renders nothing for it.
 * `error` is only ever a CRM that failed to answer, which is worth telling the
 * cashier about: an empty panel would read as "no rewards" and the customer
 * would be sent away without them.
 */
export type LoyaltyState =
  | { status: "off" }
  | { status: "loading" }
  | { status: "error" }
  | {
      status: "ready";
      member: LoyaltyMember | null;
      rewards: LoyaltyReward[];
      /** The CRM does not know this phone number. The till never signs anyone
       *  up, so there are no points and no rewards on this bill. */
      notMember?: boolean;
    };

type ApiReply = {
  enabled?: boolean;
  not_member?: boolean;
  member?: LoyaltyMember | null;
  rewards?: LoyaltyReward[];
};

export type Loyalty = {
  state: LoyaltyState;
  /** The ticked reward's id, or nothing — one reward per bill. Sent with the
   *  order as `crm_reward_ids`. */
  selected: number[];
  /** Tick a reward (replacing any other), or untick the one that is ticked. */
  toggle: (rewardId: number) => void;
  /** The ticked reward itself, when there is one. */
  reward: LoyaltyReward | null;
  /** The product a free-item reward is taken as; null until the cashier picks. */
  freePick: FreePick | null;
  setFreePick: (p: FreePick | null) => void;
  /**
   * Ask the CRM again for the same customer.
   *
   * The reason this exists is a real counter situation: the cashier picks the
   * customer, and only *then* does the customer open their phone and redeem
   * something. That voucher did not exist when we looked, so nothing on the
   * screen will ever show it — the panel is not a live feed. This is how the
   * cashier says "look again" without dropping the customer and re-picking
   * them, which would lose every tick already made.
   */
  refresh: () => void;
  /** True while `refresh` is in flight, so the list can stay put and the
   *  control can spin rather than the whole panel collapsing to a spinner. */
  refreshing: boolean;
  /**
   * Show this customer their own CRM page — points, tier, history, wallet —
   * in the device's in-app browser.
   *
   * Anything but `opened` is for the caller to word — this does not, because
   * the wording belongs on the screen that raised it. `not_a_member` is worth
   * telling apart from `failed`: it is not a fault and retrying cannot fix it.
   */
  openViewer: () => Promise<CrmViewerResult>;
  /** True while the link is being minted, so the control can spin. */
  viewerOpening: boolean;
};

/**
 * Look up the chosen customer's loyalty standing, and hold the cashier's
 * reward ticks until the bill is paid.
 *
 * Pass the signed-in branch and the selected customer's id (null when there is
 * none). Changing the customer — including to null, when the cart is cleared —
 * drops the previous member and every tick with them: a reward belongs to one
 * customer, and carrying a tick across to the next bill would confirm a
 * stranger's voucher.
 *
 * At a branch that is not in the rollout this does nothing whatsoever. No
 * lookup is sent, so those tills are unchanged down to the requests they make.
 */
/**
 * Is this branch in the CRM rollout?
 *
 * Read once per branch from the same `/branches` feed the login screen uses,
 * exactly as self-ordering does it. Fails closed — a feed that will not answer
 * means no CRM — and starts false, so nothing can slip a request out of a
 * branch that should never make one before the answer lands.
 */
export function useCrmEnabled(branchId: string | null | undefined): boolean {
  const [allowed, setAllowed] = useState(false);
  useEffect(() => {
    let cancelled = false;
    if (!branchId) {
      setAllowed(false);
      return;
    }
    (async () => {
      try {
        const res = await apiFetch("/branches");
        if (!res.ok || cancelled) return;
        const list = await safeJson<any[]>(res, []);
        const b = (Array.isArray(list) ? list : []).find(
          (x: any) => String(x?.id) === String(branchId),
        );
        if (!cancelled) setAllowed(!!b?.crm_loyalty_enabled);
      } catch {
        if (!cancelled) setAllowed(false); // fail closed
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [branchId]);

  return allowed;
}

/**
 * Show one customer their own CRM page in the device's in-app browser.
 *
 * Split out from `useLoyalty` because the cart is not the only place that
 * wants it: the admin customer profile offers the same thing, and it has no
 * basket, no rewards and no reason to run a member lookup to reach one link.
 *
 * Resolves false when there was nothing to open — no customer, a branch
 * outside the rollout, a CRM that would not mint a link, or a tablet with no
 * browser to hand it to. The caller does the telling, because the wording
 * belongs on the screen that raised it.
 */
/**
 * What came of trying to open a customer's CRM page.
 *
 * `not_a_member` is deliberately not folded into `failed`. The shop's customer
 * book is not the loyalty programme's membership list, so somebody in it who
 * never joined is an ordinary thing to find — and "couldn't open it, try
 * again" would send whoever tapped into retrying something that can never work.
 */
export type CrmViewerResult = "opened" | "not_a_member" | "failed";

export function useCrmViewer(customerId: string | null | undefined): {
  open: () => Promise<CrmViewerResult>;
  opening: boolean;
} {
  // Who is selected *now*, for a minted link to check itself against when it
  // lands. Someone can pick the wrong customer and correct it faster than the
  // CRM answers, and opening the stale link would put a stranger's name, spend
  // and order history on a screen the customer is looking at. Scoped to the
  // customer alone: a reward refresh moves on without touching this, and is no
  // reason to refuse a link that is still for the right person.
  const customerRef = useRef(customerId);
  useEffect(() => {
    customerRef.current = customerId;
  }, [customerId]);

  const [opening, setOpening] = useState(false);

  const open = useCallback(async (): Promise<CrmViewerResult> => {
    if (!customerId) return "failed";

    let url = "";
    setOpening(true);
    try {
      const res = await apiFetch("/crm/viewer-link", {
        method: "POST",
        body: JSON.stringify({ customer_id: customerId }),
      });
      if (!res.ok) return "failed";
      const body = await safeJson<{
        enabled?: boolean;
        reason?: string;
        url?: string;
      }>(res, {});
      // `enabled: false` covers every ordinary reason there is nothing to
      // open. A branch outside the rollout or a customer with no phone means
      // the button should not have been drawn at all; `not_a_member` is the
      // one the person who tapped actually needs telling about.
      if (!body.enabled) {
        return body.reason === "not_a_member" ? "not_a_member" : "failed";
      }
      // The customer was corrected while this was in flight. Opening now would
      // put the wrong person's points, spend and history on a screen the
      // customer themselves may be looking at.
      if (customerRef.current !== customerId) return "failed";
      url = (body.url || "").trim();
      // The backend already refuses anything that is not https, so this is the
      // second lock on the same door — but this is the one line in the app
      // that hands a CRM value straight to a browser, and it carries what
      // amounts to a login for that member.
      if (!url.toLowerCase().startsWith("https://")) return "failed";
    } catch {
      // apiFetch has already reported it; the tablet is offline or the backend
      // is unreachable, and the screen carries on exactly as it was.
      return "failed";
    } finally {
      // The spinner covers the round trip and stops there. It deliberately
      // does not stay up for the browser: `openBrowserAsync` only resolves
      // when the tab is closed again, which can be minutes.
      setOpening(false);
    }

    try {
      // An in-app browser, not an embedded WebView: the page is the CRM's, it
      // sets its own cookies, and a customer being shown their own account
      // should be able to see whose address bar it is.
      await whileAway(() => WebBrowser.openBrowserAsync(url, {
        showTitle: true,
        toolbarColor: C.surface,
        controlsColor: C.brand,
        enableBarCollapsing: false,
        dismissButtonStyle: "close",
      }));
      return "opened";
    } catch {
      // No browser on the tablet to hand it to. Rare, and nothing anyone can
      // do about it there and then, but silence would read as a dead button
      // they keep pressing.
      return "failed";
    }
  }, [customerId]);

  return { open, opening };
}

export function useLoyalty(
  branchId: string | null | undefined,
  customerId: string | null | undefined,
): Loyalty {
  const [state, setState] = useState<LoyaltyState>({ status: "off" });
  const [selected, setSelected] = useState<number[]>([]);
  const [freePick, setFreePick] = useState<FreePick | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [refreshing, setRefreshing] = useState(false);

  const allowed = useCrmEnabled(branchId);

  // A cashier can pick the wrong customer and correct it faster than the CRM
  // answers. Without this the first (slower) reply would land last and put
  // somebody else's rewards on the bill.
  const liveRef = useRef(0);

  // Ticks belong to one customer, so a change of customer drops them. A
  // *refresh* must not: the cashier may already have ticked two rewards before
  // the third was redeemed, and clearing those would be a worse bug than the
  // stale list this button exists to fix.
  useEffect(() => {
    setSelected([]);
    setFreePick(null);
  }, [customerId]);

  // Whether the next run is a manual refresh rather than a first look. A ref,
  // not state: it is set by the button and read by the effect it triggers, and
  // a second render in between would be pointless.
  const manualRef = useRef(false);

  useEffect(() => {
    const ticket = ++liveRef.current;
    const manual = manualRef.current;
    manualRef.current = false;
    if (!allowed || !customerId) {
      setState({ status: "off" });
      return;
    }
    // A first look at a customer replaces the panel with a spinner — there is
    // nothing on screen worth keeping. A refresh keeps the list exactly where
    // it is and spins the button instead, because the cashier is mid-sale and
    // the rewards jumping about under their finger is how the wrong one gets
    // ticked.
    if (manual) setRefreshing(true);
    else setState({ status: "loading" });
    (async () => {
      try {
        const res = await apiFetch("/crm/member", {
          method: "POST",
          body: JSON.stringify({ customer_id: customerId }),
        });
        if (ticket !== liveRef.current) return;
        if (!res.ok) {
          // A 404 is the customer row itself being gone, which is the cart's
          // problem and not something a loyalty banner can help with.
          setState(res.status === 404 ? { status: "off" } : { status: "error" });
          return;
        }
        const body = await safeJson<ApiReply>(res, {});
        if (ticket !== liveRef.current) return;
        const rewards = Array.isArray(body.rewards) ? body.rewards : [];
        setState(
          body.enabled
            ? {
                status: "ready",
                member: body.member ?? null,
                rewards,
                notMember: !!body.not_member,
              }
            : { status: "off" },
        );
        // Drop ticks for anything the CRM no longer offers. Between the first
        // look and this one a voucher may have been confirmed on another till,
        // or expired; sending its id would be a silent no-op, and the cashier
        // would have handed something over believing it was recorded.
        setSelected((ids) =>
          ids.filter((id) => rewards.some((r) => r.id === id && r.redeemable)),
        );
      } catch {
        // apiFetch already reported it to Sentry; the tablet is offline or the
        // backend is unreachable, and the cart carries on without a panel.
        if (ticket === liveRef.current) setState({ status: "error" });
      } finally {
        // Whatever happened, the button stops spinning. Ticks are deliberately
        // left alone on failure: the list comes back on a successful retry and
        // the cashier finds their work where they left it.
        if (ticket === liveRef.current) setRefreshing(false);
      }
    })();
  }, [allowed, customerId, attempt]);

  // One reward per bill: ticking one replaces whatever was ticked, and the
  // product picked for a free-item reward goes with the reward it was for.
  const toggle = useCallback((rewardId: number) => {
    setSelected((ids) => (ids.includes(rewardId) ? [] : [rewardId]));
    setFreePick(null);
  }, []);

  const refresh = useCallback(() => {
    manualRef.current = true;
    setAttempt((n) => n + 1);
  }, []);

  const { open: openViewer, opening: viewerOpening } = useCrmViewer(customerId);

  const reward =
    state.status === "ready" && selected.length
      ? state.rewards.find((r) => r.id === selected[0] && r.redeemable) ?? null
      : null;

  return {
    state,
    selected,
    toggle,
    reward,
    freePick,
    setFreePick,
    refresh,
    refreshing,
    openViewer,
    viewerOpening,
  };
}

/**
 * Can this reward be spent on a bill of `orderTotal`?
 *
 * A voucher with no threshold always can — most have none, and `null` here
 * means "no minimum", never zero.
 */
export function meetsMinimum(reward: LoyaltyReward, orderTotal: number): boolean {
  return reward.min_order_amount == null || orderTotal >= reward.min_order_amount;
}

/**
 * Ticked rewards the bill is no longer big enough for.
 *
 * Checked again at checkout rather than trusting the tick, because the basket
 * moves after a reward is ticked: a cashier removes a line, or edits a
 * quantity, and a bill that cleared the threshold a moment ago no longer does.
 * The CRM would drop those voucher ids silently, so the reward would be handed
 * over with nothing recording it.
 *
 * `paid` is what the customer pays — the bill after the reward — because that
 * is the amount the CRM checks the minimum against (see crmReward
 * `billAfterReward`).
 */
export function rewardsBelowMinimum(
  loyalty: Loyalty,
  paid: number,
): LoyaltyReward[] {
  if (loyalty.state.status !== "ready") return [];
  return loyalty.state.rewards.filter(
    (r) => loyalty.selected.includes(r.id) && !meetsMinimum(r, paid),
  );
}
