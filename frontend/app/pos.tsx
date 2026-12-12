import { useEffect, useState, useMemo, useCallback, useRef } from "react";
import {
  View,
  Text,
  StyleSheet,
  TouchableOpacity,
  FlatList,
  Image,
  TextInput,
  ScrollView,
  RefreshControl,
  ActivityIndicator,
  Platform,
  KeyboardAvoidingView,
  useWindowDimensions,
} from "react-native";
import { SafeAreaView, useSafeAreaInsets } from "react-native-safe-area-context";
import { StatusBar } from "expo-status-bar";
import { useRouter, useFocusEffect } from "expo-router";
import { Ionicons, MaterialCommunityIcons } from "@expo/vector-icons";
import PhoneInput from "../components/PhoneInput";
import Modal from "../components/Modal";
import { redactProps } from "../lib/logrocket";
import { phoneMatchKey } from "../lib/phone";
import { usePrinter } from "../lib/printerHost";
import { setBusy } from "../lib/otaAutoUpdate";
import { holdLock } from "../lib/appLock";
import { useSelfOrderPrinting } from "../lib/useSelfOrderPrinting";
import { useCsSlipPrinting } from "../lib/useCsSlipPrinting";
import { useReadOnly } from "../lib/readOnly";
import { useSuggestions, type Suggestion } from "../lib/useSuggestions";
import {
  addOnSlipLines, baseProductId, canAddIn, categoriesByProduct, cleanPicks, lineGross, lineKey,
  parseAddOnFeed, pickedIn, toOrderItem, unmetCategory,
  type AddOnCategory, type AddOnPick,
} from "../lib/addOns";
import { loadLocalPrinterConfig, loadPackerPrinterConfig, printerForSlip } from "../lib/localPrinterConfig";
import { listJobs } from "../lib/printerQueue";
import { AppShell, TopBar, isWideSize, railWidth, useDense } from "../components/AppShell";
import { apiErrorMessage, apiFetch, clearAuthToken, safeJson } from "../lib/api";
import AsyncStorage from "@react-native-async-storage/async-storage";
import * as Sentry from "@sentry/react-native";
import qrcode from "qrcode-generator";
import { C, MONO, R } from "../lib/theme";
import { showAlert, confirmDialog, showToast, isDialogOpen } from "../lib/dialog";
import { Btn, Empty, Money, SearchField, Tag } from "../lib/ui";
import { FALLBACK_CUSTOM_TYPES, customTypeNames, methodLabel } from "../lib/payments";
import {
  useLoyalty,
  meetsMinimum,
  rewardDiscount,
  rewardsBelowMinimum,
  spreadDiscount,
  type FreePick,
  type Loyalty,
  type LoyaltyReward,
} from "../lib/loyalty";
import { t as tr, useT } from "../lib/i18n";
import { useRefundDue } from "../lib/refundDue";
import {
  comboSetsWith,
  freeProductFor,
  isCombo,
  isFree,
  isAuto,
  isFreeLine,
  freeQtyFor,
  picksFree,
  billBeforeDiscounts,
  meetsMinimum as meetsPromoMinimum,
  presetDetails,
  reconcileDiscounts,
  type DiscountPreset,
} from "../lib/discountRules";

const API = `${process.env.EXPO_PUBLIC_BACKEND_URL}/api`;
const AUTH_KEY = "bravepos:auth:v1";
const RAIL_KEY = "bravepos:rail-collapsed:v1";

async function doLogout(): Promise<void> {
  try {
    await apiFetch("/auth/logout", { method: "POST", body: JSON.stringify({}) });
  } catch {}
  clearAuthToken();
  try { await AsyncStorage.removeItem(AUTH_KEY); } catch {}
}

// How often we poll the backend for Beam charge status while a QR is on screen.
const BEAM_POLL_INTERVAL_MS = 3000;
// Same cadence for polling the Omise payment-link charge status.
const OMISE_POLL_INTERVAL_MS = 3000;

// Render an arbitrary string (e.g. an Omise hosted-checkout URL) as a QR-code
// data URI that <Image> can display.  Uses error-correction level "M" and
// auto type number (0 = smallest that fits).
function makeQrDataUrl(text: string): string | null {
  try {
    const qr = qrcode(0, "M");
    qr.addData(text);
    qr.make();
    return qr.createDataURL(6, 8);
  } catch {
    return null;
  }
}

// ---- Types ----
type Category = { id: string; name: string; name_th?: string; color: string; order: number };
type Product = {
  id: string;
  name: string;
  name_th?: string;
  price: number;
  category_id: string;
  image_url: string;
  image_base64?: string;
  is_favorite: boolean;
};
// ``suggested`` marks a line that entered the cart from the upsell strip
// rather than the product grid.  It rides to the backend untouched — the
// order POST sends `items: cart` verbatim — and is the only way to answer
// whether the strip is earning its screen space.
type CartItem = {
  product_id: string;
  name: string;
  price: number;
  qty: number;
  discount?: number;
  // Which discount the line carries when the branch uses discount presets:
  // the preset's id + name, or DISCOUNT_OTHER with the cashier's reason.
  // Ride to the backend inside `items` like `suggested`; absent at a branch
  // without presets, so its order POST is byte-for-byte what it always was.
  discount_type_id?: string;
  discount_label?: string;
  discount_reason?: string;
  // Free-item lines only (lib/discountRules): `product_id` is a key unique to
  // the free line, `real_product_id` the product itself, `free_of` the line
  // that earned it. Mapped back to the real product before the order POST.
  real_product_id?: string;
  free_of?: string;
  // Stored on the bill for audit (lib/discountRules): a promotion's free
  // item, and how the promotion applied to this line in words.
  is_free?: boolean;
  // A free line the till put on by itself (a preset with "Apply
  // automatically", e.g. dry ice): it uses no line's discount slot, and the
  // cashier can neither change its quantity nor take it off.
  auto?: boolean;
  // On a line that qualifies for an automatic free item: the promotions the
  // customer said no to (lib/discountRules — reconcile leaves their free
  // line off), and the ones the till has already asked about, so adding the
  // same product again follows the first answer. Till-only; dropped from
  // the order POST.
  auto_off?: string[];
  auto_asked?: string[];
  discount_logic?: string;
  // On a line earning a category free item: the product the cashier picked.
  free_pick?: string;
  suggested?: boolean;
  // Lines with add-ons (lib/addOns): `product_id` is a key built from the
  // product and its picks, `base_product_id` the product itself, `add_ons`
  // the picks (qty per unit of the line). Mapped back before the order POST.
  base_product_id?: string;
  add_ons?: AddOnPick[];
};
// A preset from the backoffice's Discounts page (GET /discount-types?v=3) —
// see lib/discountRules for combinations and free items.
// The dropdown's last entry: a hand-typed ฿/% discount that needs a reason.
// The label is what the backend keys the SeaTalk alert on.
const DISCOUNT_OTHER = "other";

/**
 * A line's answers to automatic free items, updated: each preset id in
 * `asked` now counts as asked, and is off exactly when it is in `off`. Ids
 * not in `asked` keep their earlier answer. Empty lists are left off the line.
 */
function autoAnswers(
  l: { auto_off?: string[]; auto_asked?: string[] },
  asked: string[],
  off: string[],
): { auto_off?: string[]; auto_asked?: string[] } {
  const askedNow = Array.from(new Set([...(l.auto_asked || []), ...asked]));
  const offNow = Array.from(
    new Set([...(l.auto_off || []).filter((id) => !asked.includes(id)), ...off.filter((id) => asked.includes(id))]),
  );
  return {
    auto_asked: askedNow.length ? askedNow : undefined,
    auto_off: offNow.length ? offNow : undefined,
  };
}
const DISCOUNT_OTHER_LABEL = "Other";
type DiscountChoice = {
  discount_type_id?: string;
  discount_label?: string;
  discount_reason?: string;
  free_pick?: string;
};
// `phone` is null, not "", for a customer with no number on file — that is what
// the column stores, so it is what the API sends. Every read here goes through
// `c.phone || ""` or a `!c.phone` guard, which treat null and undefined alike.
type Customer = { id: string; name: string; phone?: string | null; last_visit?: string; color: string };
type Order = {
  id: string;
  order_number: string;
  items: CartItem[];
  subtotal: number;
  total: number;
  status: string;
  source: string;
  delivery_provider?: string;
  delivery_status?: string;
  created_time: string;
};
type ParkedOrder = {
  id: string;
  // Matches the backend's ParkedOrderSerializer, which exposes `name` (not
  // `label`) and has no `subtotal` field at all — the amount shown in the
  // list is computed client-side from `items` instead.
  name: string;
  items: CartItem[];
  created_at: string;
};

const THB = (n: number) => `฿${n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

export default function POS() {
  useT(); // re-render this screen when the language changes
  const router = useRouter();
  // Late self-order payments waiting at Orders › Refund due (the rail badge).
  const refundDue = useRefundDue();
  const insets = useSafeAreaInsets();
  // The app's one receipt printer, mounted in the root layout (printerHost),
  // so a self-order printing while Stock or Orders is open still gets its logo.
  const { printReceipt, retryQueuedNow } = usePrinter();
  // The URL is just a display hint.  Real auth state lives in AsyncStorage and
  // gets loaded on mount, so manual URL edits can't desync role / branch from
  // the actual session token.
  const [staff, setStaff] = useState<string>("");
  const [role, setRole] = useState<string>("");
  const [activeBranchId, setActiveBranchId] = useState<string>("");
  const [activeBranchName, setActiveBranchName] = useState<string>("");
  const [authLoaded, setAuthLoaded] = useState(false);
  const isAdmin = role === "admin";

  // Customers ordering on their own phones can't print their own slip — the
  // printer is here.  Poll for orders they've paid for and print them.  This
  // screen stays mounted under /admin, so the poll keeps running there; the
  // slips go to the root printer, which is on the display either way.  Mounted only here,
  // never in admin.tsx: both screens can be mounted at once, and that would
  // double every receipt.  Waits for auth — the endpoint is session-scoped.
  // Gated on the branch's self_order_enabled flag inside the hook — a branch
  // that doesn't use self-ordering never polls and never prints.
  const highVolumeBranch = useSelfOrderPrinting(printReceipt, activeBranchName, authLoaded, activeBranchId);
  // The customer-service branch's tablet prints the kitchen slips for orders
  // taken in the backoffice.  Gated on the branch's is_cs flag inside the hook.
  useCsSlipPrinting(printReceipt, authLoaded, activeBranchId);
  // That tablet is read-only (lib/readOnly.ts): no selling, so the screen
  // below is a notice instead of the menu and cart.  The slip poller above
  // keeps running regardless.
  const readOnly = useReadOnly();

  useEffect(() => {
    (async () => {
      try {
        const raw = await AsyncStorage.getItem(AUTH_KEY);
        const parsed = raw ? JSON.parse(raw) : null;
        if (!parsed?.token) {
          router.replace("/");
          return;
        }
        setStaff(parsed.staff?.name || "");
        setRole(parsed.staff?.role || "");
        setActiveBranchId(parsed.branch?.id || "");
        setActiveBranchName(parsed.branch?.name || "");
        setAuthLoaded(true);
      } catch {
        router.replace("/");
      }
    })();
  }, [router]);
  const { width, height } = useWindowDimensions();
  const [railPref, setRailPref] = useState<boolean | null>(null);
  useEffect(() => {
    AsyncStorage.getItem(RAIL_KEY)
      .then((v) => setRailPref(v === null ? null : v === "1"))
      .catch(() => {});
  }, []);
  // Default to collapsed on a typical tablet, where the 195px rail is exactly
  // what the category column needs.
  const railCollapsed = railPref ?? width < 1280;
  const toggleRail = () => {
    const next = !railCollapsed;
    setRailPref(next);
    AsyncStorage.setItem(RAIL_KEY, next ? "1" : "0").catch(() => {});
  };
  // `isWide` is the four-zone layout: navy rail, categories, grid, cart. It
  // must match the shell's own threshold or the rail and the columns disagree
  // about which layout is on screen.
  const isWide = isWideSize(width, height);
  const isMid = width >= 600;
  // Real tablets are not the 1536px the design was drawn at — a Galaxy Tab is
  // 1138. Holding the mockup's fixed 262 + 466 there leaves ~170px for the
  // grid and crushes the cards, so the furniture is derived from the viewport
  // and only *reaches* the design's numbers on a screen wide enough for them.
  const railW = railWidth(isWide, railCollapsed);
  const L = useMemo(() => {
    const clamp = (n: number, lo: number, hi: number) => Math.max(lo, Math.min(hi, n));
    if (!isWide) {
      return {
        cart: 0,
        cat: 0,
        showCat: false,
        cols: isMid ? 3 : 2,
        actionBar: 0,
        tight: false,
      };
    }
    const cart = Math.round(clamp(width * 0.32, 320, 466));
    const cat = Math.round(clamp(width * 0.18, 196, 262));
    // The column only earns its width if the grid still has room for two
    // readable cards beside it; otherwise the categories become a strip.
    const free = width - railW - cart - 32;
    const showCat = free - cat - 14 - 44 >= 340;
    const gridW = free - (showCat ? cat + 14 : 0);
    return {
      cart,
      cat,
      showCat,
      cols: clamp(Math.round((gridW - 44) / 175), 2, 4),
      // Short tablets (712px tall) can't spare 88px for the action bar.
      actionBar: height < 800 ? 68 : 88,
      tight: (gridW - 44) / 4 < 150,
    };
  }, [width, height, isWide, isMid, railW]);
  const gridCols = L.cols;

  const [categories, setCategories] = useState<Category[]>([]);
  const [products, setProducts] = useState<Product[]>([]);
  // "all" is every product in the branch's order (dragged in the backoffice
  // catalogue's "Till order" view); a category shows its part of that list.
  const [activeCat, setActiveCat] = useState<string>("all");
  const [cart, setCart] = useState<CartItem[]>([]);
  const [editItem, setEditItem] = useState<CartItem | null>(null); // cart-item edit modal
  // Add-on categories from the backoffice (lib/addOns), and the picker: the
  // product being added (or the cart line being changed) and its categories.
  const [addOnCats, setAddOnCats] = useState<AddOnCategory[]>([]);
  const addOnsByProduct = useMemo(() => categoriesByProduct(addOnCats), [addOnCats]);
  const [addOnPick, setAddOnPick] = useState<{
    product: Product;
    cats: AddOnCategory[];
    suggested?: boolean;
    /** Set when changing the add-ons of a line already in the cart. */
    line?: CartItem;
  } | null>(null);
  // The branch's discount presets, or null when the branch doesn't use them —
  // null keeps the cart-item modal's plain ฿/% box, exactly as before.
  const [discountPresets, setDiscountPresets] = useState<DiscountPreset[] | null>(null);
  // Read by commitCart, which runs inside setCart's updater — a ref so it
  // always sees the latest feed rather than the one from its first render.
  const presetsRef = useRef<DiscountPreset[] | null>(null);
  useEffect(() => {
    presetsRef.current = discountPresets;
  }, [discountPresets]);
  // Whether the customer slip lists the bill's free items (at ฿0, "ฟรี").
  // Off unless the discount feed says so, so other branches print as before.
  const [freeOnSlip, setFreeOnSlip] = useState(false);
  // Every cart change goes through here so combinations and free items are
  // recomputed from what is actually in the cart (lib/discountRules).
  const commitCart = useCallback((fn: (c: CartItem[]) => CartItem[]) => {
    setCart((c) => reconcileDiscounts(fn(c), presetsRef.current));
  }, []);
  const [customer, setCustomer] = useState<Customer | null>(null);
  // The chosen customer's points and rewards. Fetched here, while the basket
  // is still being built, so the CRM round trip is over long before anyone
  // taps Pay. A branch outside the rollout sends no lookup at all.
  const loyalty = useLoyalty(activeBranchId, customer?.id);
  const [search, setSearch] = useState("");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [parkedCount, setParkedCount] = useState(0);
  // Order Hub is switched off — nobody was using the kanban, and a paid bill
  // now lands as "completed" rather than waiting in a column.  Left commented
  // rather than deleted so it can come back if a kitchen screen is wanted.
  // const [orderHubCount, setOrderHubCount] = useState(0);

  // modal states
  const [showPayment, setShowPayment] = useState(false);
  const [showCustomer, setShowCustomer] = useState(false);
  // The product picker for a free-item CRM reward.
  const [showFreePick, setShowFreePick] = useState(false);
  // const [showOrderHub, setShowOrderHub] = useState(false);
  const [showParked, setShowParked] = useState(false);
  const [showCart, setShowCart] = useState(false); // mobile cart sheet
  const [showSuccess, setShowSuccess] = useState<null | {
    order_number: string;
    total: number;
    paid: number;
    change: number;
    method: string;
  }>(null);
  // Surfaces the local-print outcome inside SuccessModal so the cashier
  // knows whether the receipt actually came out of the printer — or got
  // queued because the printer is offline / unreachable.  `null` = not
  // attempted (no local printer configured) so we render nothing.
  const [printStatus, setPrintStatus] = useState<
    | null
    | { state: "printing" }
    | { state: "printed" }
    | { state: "queued"; error?: string }
  >(null);
  const [sidebarOpen, setSidebarOpen] = useState(false);

  // Selling gate: until a shift is open, the product grid / cart are blocked.
  // `null` = still loading (render nothing rather than flash the gate).
  const [shiftOpen, setShiftOpen] = useState<boolean | null>(null);
  const [showOpenShift, setShowOpenShift] = useState(false);
  const [startCash, setStartCash] = useState("0");
  const [openingShift, setOpeningShift] = useState(false);

  // A sale in progress holds back an update restart (lib/otaAutoUpdate):
  // items in the cart, or any of this screen's popups open — payment (which
  // covers a QR waiting to be paid), the bill-done slip, opening a shift.
  const saleBusy =
    cart.length > 0 ||
    showPayment ||
    showCustomer ||
    showParked ||
    showCart ||
    !!showSuccess ||
    !!editItem ||
    showOpenShift ||
    openingShift;
  useEffect(() => {
    setBusy("sale", saleBusy);
  }, [saleBusy]);
  useEffect(() => () => setBusy("sale", false), []);

  // Receipts sitting in the retry queue = prints that silently failed. Polled
  // rather than pushed, because the queue is drained by a background timer in
  // useStarPrinter that this screen doesn't own.
  const [queuedPrints, setQueuedPrints] = useState(0);
  useEffect(() => {
    let stop = false;
    const tick = async () => {
      try {
        const jobs = await listJobs();
        if (!stop) setQueuedPrints(jobs.length);
      } catch {
        // Queue unreadable (web, or first run) — leave the count alone.
      }
    };
    tick();
    const t = setInterval(tick, 15_000);
    return () => { stop = true; clearInterval(t); };
  }, []);

  // Wall clock for the top bar. A minute is plenty — this is not a stopwatch.
  const [clock, setClock] = useState(() => new Date());
  useEffect(() => {
    const t = setInterval(() => setClock(new Date()), 30_000);
    return () => clearInterval(t);
  }, []);

  const loadShift = useCallback(async () => {
    try {
      const cur = await apiFetch(`${API}/shifts/current`).then((r) => safeJson<any>(r, null));
      setShiftOpen(!!(cur && cur.id));
    } catch {
      // Treat a failed lookup as "no shift" so the cashier is told to open one
      // rather than silently selling against a closed drawer.
      setShiftOpen(false);
    }
  }, []);
  useEffect(() => { loadShift(); }, [loadShift]);
  // Re-check on focus so closing a shift in the admin Drawer re-raises the gate
  // the moment the cashier returns to the POS screen.
  useFocusEffect(useCallback(() => { loadShift(); }, [loadShift]));

  const openShift = async () => {
    if (openingShift) return;
    setOpeningShift(true);
    try {
      await apiFetch(`${API}/shifts/open`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ start_cash: parseFloat(startCash) || 0, opened_by: staff || "Admin" }),
      });
      setShowOpenShift(false);
      setStartCash("0");
      await loadShift();
    } catch (e) {
      console.error("open shift failed", e);
    } finally {
      setOpeningShift(false);
    }
  };

  // Load initial data. `silent` skips the full-screen spinner (used by
  // pull-to-refresh, which shows its own inline spinner instead).
  // Fails closed: any error (or a backend that predates the endpoint) leaves
  // the till on the plain discount box rather than an empty dropdown.
  const loadDiscountTypes = useCallback(async () => {
    try {
      // v=2: this build understands combinations and free items; an older
      // till asks without it and is never sent either.
      // v3: also free items the cashier picks from a category.
      // v4: also free items the till adds by itself (auto_apply), and
      // free_on_slip.
      const res = await apiFetch(`${API}/discount-types?v=4`);
      if (!res.ok) { setDiscountPresets(null); setFreeOnSlip(false); return; }
      const body = await safeJson<any>(res, null);
      setDiscountPresets(
        body?.enabled && Array.isArray(body.discount_types) ? body.discount_types : null,
      );
      setFreeOnSlip(body?.free_on_slip === true);
    } catch {
      setDiscountPresets(null);
      setFreeOnSlip(false);
    }
  }, []);
  // Re-read whenever a line is opened, so a preset added in the backoffice
  // shows up without restarting the till.
  const openItemEditor = (item: CartItem) => {
    setEditItem(item);
    loadDiscountTypes();
  };

  const reloadPosData = useCallback(async (silent = false) => {
    if (!silent) setLoading(true);
    try {
      const [catsRes, prodsRes, addOnRes] = await Promise.all([
        apiFetch(`${API}/categories`),
        apiFetch(`${API}/products`),
        // Fails open: a backend without add-ons (404) or a network blip
        // leaves the till adding products exactly as before.
        apiFetch(`${API}/add-on-categories`).catch(() => null),
      ]);
      const cats: Category[] = await catsRes.json();
      const prods: Product[] = await prodsRes.json();
      setCategories(Array.isArray(cats) ? cats : []);
      setProducts(Array.isArray(prods) ? prods : []);
      setAddOnCats(addOnRes && addOnRes.ok ? parseAddOnFeed(await safeJson<unknown>(addOnRes, null)) : []);
    } catch (e) {
      console.error("Load failed", e);
    } finally {
      if (!silent) setLoading(false);
    }
    refreshBadges();
    loadDiscountTypes();
  }, [loadDiscountTypes]);

  const onRefresh = useCallback(async () => {
    setRefreshing(true);
    try { await reloadPosData(true); } finally { setRefreshing(false); }
  }, [reloadPosData]);

  useEffect(() => {
    reloadPosData();
  }, [reloadPosData]);

  const refreshBadges = async () => {
    try {
      const po = await apiFetch(`${API}/parked-orders`).then((r) => safeJson<any[]>(r, []));
      setParkedCount(po.length);
      // The /orders?source=delivery fetch that used to run alongside this one
      // existed only to count active deliveries for the Order Hub badge, so it
      // goes with the hub.
      // const oh = await apiFetch(`${API}/orders?source=delivery`).then((r) => safeJson<Order[]>(r, []));
      // setOrderHubCount(oh.filter((o: Order) => o.delivery_status === "DELIVERING").length);
    } catch {}
  };

  // Derived
  const filteredProducts = useMemo(() => {
    let list = products;
    if (search.trim()) {
      const s = search.toLowerCase();
      list = list.filter((p) => p.name.toLowerCase().includes(s) || p.name_th?.includes(search));
    } else if (activeCat === "all") {
      // already in the backend's order
    } else if (activeCat === "favorite") {
      list = list.filter((p) => p.is_favorite);
    } else {
      list = list.filter((p) => p.category_id === activeCat);
    }
    return list;
  }, [products, activeCat, search]);

  // Per-category counts for the category column. Shown beside each row so a
  // cashier knows an empty grid means "nothing in here" rather than "still
  // loading" before they tap.
  const catCounts = useMemo(() => {
    const m: Record<string, number> = { favorite: 0 };
    for (const p of products) {
      if (p.is_favorite) m.favorite += 1;
      m[p.category_id] = (m[p.category_id] || 0) + 1;
    }
    return m;
  }, [products]);

  // Name of the category currently on screen — the grid header states what
  // you are looking at, which matters once the strip became a column.
  const activeCatName = useMemo(() => {
    if (search.trim()) return tr("pos.results_for", { q: search.trim() });
    if (activeCat === "all") return tr("pos.all_products");
    if (activeCat === "favorite") return tr("pos.favorites");
    return categories.find((c) => c.id === activeCat)?.name || tr("common.products");
  }, [activeCat, categories, search]);

  // Subtotal is the gross line value; discounts are per-product only (no
  // common/order-level discount). A line discount is clamped to its line total.
  // A promotion's free item is not on the bill (it only leaves stock), so it
  // counts toward neither figure.
  // A line's gross includes its add-ons (lib/addOns `lineGross`).
  const subtotal = useMemo(
    () => cart.reduce((s, i) => (isFreeLine(i) ? s : s + lineGross(i)), 0),
    [cart]
  );
  const lineDiscountAmount = useMemo(
    () =>
      cart.reduce(
        (s, i) => (isFreeLine(i) ? s : s + Math.min(i.discount || 0, lineGross(i))),
        0,
      ),
    [cart]
  );
  // A CRM reward worth baht or per cent comes off the bill as a whole; it is
  // spread over the lines only when the order is sent (see handlePaySuccess).
  // Zero at every branch without CRM loyalty, so those bills are unchanged.
  const crmDiscount = rewardDiscount(loyalty.reward, subtotal - lineDiscountAmount);
  const discountAmount = lineDiscountAmount + crmDiscount;
  // One promotion per bill: a shop promotion (any line discount, including a
  // hand-typed one, or a promotion's free item) and a CRM reward never share a
  // bill. Checked where either is chosen. A free item the till adds by itself
  // (dry ice) is not a promotion the customer chose, so it doesn't count.
  const shopPromotionOn = cart.some(
    (i) => !i.auto && (isFreeLine(i) || (i.discount || 0) > 0 || !!i.discount_type_id),
  );
  // Rounding lives on the bill, not on the discount. Folding it into the
  // discount changed a typed ฿10.50 into ฿10.00 and would have distorted
  // discount reporting; subtotal and discount_amount now stay exactly as
  // entered and the whole-baht adjustment is its own figure.
  //
  // Only a discounted bill rounds. Rounding an undiscounted ฿89.50 line would
  // silently change the shelf price of something nobody discounted.
  const netTotal = Math.max(0, subtotal - discountAmount);
  const total = discountAmount > 0 ? Math.round(netTotal) : netTotal;
  const roundingAdj = total - netTotal;
  const cartCount = cart.reduce((s, i) => s + i.qty, 0);

  // Upsell suggestions.  Keyed on *which* products are in the cart, so bumping
  // a quantity doesn't refetch, and gated behind the shift so the strip never
  // appears above the selling gate.  Everything about it fails open: a network
  // problem here shows no chips and nothing else.  A branch with the feature
  // switched off gets an empty list from the server, so nothing renders.
  const cartProductIds = useMemo(
    () => cart.map((i) => i.real_product_id || baseProductId(i)),
    [cart],
  );
  const suggestions = useSuggestions(
    cartProductIds,
    products,
    shiftOpen === true && !loading,
  );

  // Cart ops
  // ``opts.suggested`` is set only by the suggestion strip.  Sticky on merge:
  // a cashier who taps the chip and then bumps the qty on the cart line has
  // still opened that line from a suggestion, and erasing the attribution there
  // would quietly under-count the feature.
  //
  // A product with add-on categories opens the add-on picker first; the
  // picker calls back here with ``opts.addOns`` (possibly empty).  The line
  // is keyed by product + picks (lib/addOns), so the same picks merge into
  // one line and different picks get their own.
  const addToCart = useCallback((
    p: Product,
    opts: { suggested?: boolean; addOns?: AddOnPick[] } = {},
  ) => {
    const cats = addOnsByProduct.get(p.id);
    if (cats?.length && !opts.addOns) {
      setAddOnPick({ product: p, cats, suggested: opts.suggested });
      return;
    }
    const picks = cleanPicks(opts.addOns || []);
    const key = lineKey(p.id, picks);
    commitCart((c) => {
      const ex = c.find((i) => i.product_id === key);
      if (ex)
        return c.map((i) =>
          i.product_id === key
            ? { ...i, qty: i.qty + 1, suggested: i.suggested || opts.suggested }
            : i,
        );
      return [
        ...c,
        {
          product_id: key,
          name: p.name,
          price: p.price,
          qty: 1,
          ...(picks.length ? { base_product_id: p.id, add_ons: picks } : {}),
          ...(opts.suggested ? { suggested: true } : {}),
        },
      ];
    });
  }, [commitCart, addOnsByProduct]);

  // Change the add-ons of a line already in the cart.  Its discount comes
  // off (it was worked out on the old line); if another line already has
  // these picks, the two merge.
  const replaceAddOns = (line: CartItem, addOns: AddOnPick[]) => {
    const pid = baseProductId(line);
    const picks = cleanPicks(addOns);
    const key = lineKey(pid, picks);
    commitCart((c) => {
      const rest = c.filter((i) => i.product_id !== line.product_id && i.free_of !== line.product_id);
      const ex = rest.find((i) => i.product_id === key);
      if (ex) return rest.map((i) => (i === ex ? { ...i, qty: i.qty + line.qty } : i));
      const idx = c.findIndex((i) => i.product_id === line.product_id);
      const next: CartItem = {
        product_id: key,
        name: line.name,
        price: line.price,
        qty: line.qty,
        ...(picks.length ? { base_product_id: pid, add_ons: picks } : {}),
        ...(line.suggested ? { suggested: true } : {}),
        // Same product, other picks: the customer's free-item answers stand.
        ...(line.auto_off?.length ? { auto_off: line.auto_off } : {}),
        ...(line.auto_asked?.length ? { auto_asked: line.auto_asked } : {}),
      };
      const out = [...rest];
      out.splice(Math.min(idx, out.length), 0, next);
      return out;
    });
  };

  const addSuggestion = useCallback(
    (s: Suggestion) => {
      // Reuse addToCart rather than pushing a line here, so merge-by-product_id
      // stays in exactly one place — and stamp where the tap came from.
      addToCart(s as unknown as Product, { suggested: true });
    },
    [addToCart],
  );

  const updateQty = (pid: string, delta: number) => {
    commitCart((c) =>
      c
        .map((i) => (i.product_id === pid && !i.auto ? { ...i, qty: i.qty + delta } : i))
        .filter((i) => i.qty > 0)
    );
  };

  // Removing a free item also takes the free-item discount off the line that
  // earned it — otherwise the next reconcile would put the free line back.
  // A free line the till added by itself can't be taken off: it follows the
  // lines that earn it, and reconcile would only put it back.
  const removeItem = (pid: string) =>
    commitCart((c) => {
      const gone = c.find((i) => i.product_id === pid);
      if (gone?.auto) return c;
      return c
        .filter((i) => i.product_id !== pid)
        .map((i) =>
          gone?.free_of && i.product_id === gone.free_of
            ? {
                ...i,
                discount: undefined,
                discount_type_id: undefined,
                discount_label: undefined,
                free_pick: undefined,
              }
            : i,
        );
    });

  // Apply qty/discount edits from the cart-item modal. A zero qty removes the line.
  // `auto` is the modal's automatic free-item toggles: the ones switched off
  // (`off`) out of those it showed (`shown`) — all of them count as asked.
  const applyItemEdit = (
    pid: string,
    qty: number,
    discount: number,
    choice: DiscountChoice = {},
    auto?: { off: string[]; shown: string[] },
  ) => {
    // A combination or free item can sit on a line at ฿0 of its own (the
    // free product carries the ฿0; a combination is priced by reconcile), so
    // a picked preset keeps its label even when this line's amount is zero.
    const preset = choice.discount_type_id
      ? presetsRef.current?.find((p) => p.id === choice.discount_type_id)
      : undefined;
    let on = discount > 0 || isCombo(preset) || isFree(preset);
    // One promotion per bill: with a CRM reward ticked, the quantity change
    // still goes through but the discount does not.
    if (on && loyalty.reward) {
      showToast(tr("pos.one_promo_reward_on"));
      on = false;
      discount = 0;
    }
    commitCart((c) =>
      c
        .map((i) =>
          i.product_id === pid
            ? {
                ...i,
                qty,
                discount: on ? discount : undefined,
                discount_type_id: on ? choice.discount_type_id : undefined,
                discount_label: on ? choice.discount_label : undefined,
                discount_reason: on ? choice.discount_reason : undefined,
                discount_logic: undefined,
                free_pick: on && isFree(preset) ? choice.free_pick : undefined,
                // Not a promotion the customer chose, so a CRM reward on
                // the bill doesn't stop it either way.
                ...(auto ? autoAnswers(i, auto.shown, auto.off) : {}),
              }
            : i
        )
        .filter((i) => i.qty > 0)
    );
  };

  // ── Automatic free items: ask as they appear ─────────────────────────
  // A product that earns one (dry ice) gets it in the cart straight away;
  // the till then asks whether the customer wants it, once per line and
  // promotion. Yes keeps it — its qty follows the product's from then on;
  // No takes it off that line (`auto_off`, lib/discountRules). Driven off the
  // cart, so every way a line arrives is covered (a retrieved parked order
  // is marked asked in onRetrieve). One prompt at a time: the next pending
  // one comes up when the answer's cart change runs this again.
  const autoAskRef = useRef<{ at: number } | null>(null);
  const [autoAskRetry, setAutoAskRetry] = useState(0);
  useEffect(() => {
    const busy = autoAskRef.current;
    // Ours is up. (A dialog raised over it replaces it and its answer never
    // comes: once no dialog is open, the line is asked about again.)
    if (busy && (isDialogOpen() || Date.now() - busy.at < 1500)) return;
    const free = cart.find((f) => {
      if (!f.auto || !f.discount_type_id) return false;
      const by = cart.find((l) => l.product_id === f.free_of);
      return !!by && !by.auto_asked?.includes(f.discount_type_id);
    });
    if (!free) {
      autoAskRef.current = null;
      return;
    }
    // Somebody else's dialog is up: don't replace it, look again shortly.
    if (isDialogOpen()) {
      const id = setTimeout(() => setAutoAskRetry((n) => n + 1), 800);
      return () => clearTimeout(id);
    }
    const token = { at: Date.now() };
    autoAskRef.current = token;
    const linePid = free.free_of!;
    const presetId = free.discount_type_id!;
    const product = cart.find((l) => l.product_id === linePid)?.name || "";
    void new Promise<boolean>((resolve) =>
      showAlert(
        tr("pos.auto_free_ask_title", { name: free.name }),
        tr("pos.auto_free_ask", { name: free.name, product }),
        [
          { text: tr("pos.auto_free_no"), style: "cancel", onPress: () => resolve(false) },
          { text: tr("pos.auto_free_yes"), onPress: () => resolve(true) },
        ],
      ),
    ).then((yes) => {
      if (autoAskRef.current !== token) return; // asked again since
      autoAskRef.current = null;
      commitCart((c) =>
        c.map((l) =>
          l.product_id === linePid
            ? { ...l, ...autoAnswers(l, [presetId], yes ? [] : [presetId]) }
            : l,
        ),
      );
    });
  }, [cart, commitCart, autoAskRetry]);

  const clearCart = () => {
    setCart([]);
    setCustomer(null);
  };

  // Two fingers landing together fire both handlers, and nothing stopped the
  // second from POSTing a second /orders — a duplicate bill, and money taken
  // twice. A ref rather than state: both touches in one frame would read the
  // same stale state value and sail past a state-based guard.
  const payingRef = useRef(false);

  /**
   * Open the payment screen, unless a ticked reward has been left stranded.
   *
   * The check belongs here and not only on the tick: the basket moves after a
   * reward is ticked — a line removed, a quantity edited — and a bill that
   * cleared the threshold a moment ago may not any more. The CRM enforces the
   * minimum itself and refuses by dropping the voucher id off the order
   * without a word, so letting this through means the reward is handed across
   * the counter with nothing recording it.
   */
  const startPayment = async (afterClose?: () => void) => {
    // A free-item reward is not on the bill until the cashier says which
    // product the customer is taking.
    if (loyalty.reward?.kind === "free" && !loyalty.freePick) {
      showToast(tr("pos.crm_pick_free_item"));
      afterClose?.();
      setShowFreePick(true);
      return;
    }
    // The minimum is on the bill before the reward comes off (฿550 qualifies
    // for "฿100 off, min ฿500"); the CRM is sent the same figure.
    const stranded = rewardsBelowMinimum(loyalty, subtotal);
    if (stranded.length) {
      const r = stranded[0];
      showToast(
        tr("pos.reward_blocks_checkout", {
          title: r.title,
          amount: THB(r.min_order_amount ?? 0),
        }),
      );
      return;
    }
    afterClose?.();
    setShowPayment(true);
  };

  const handlePaySuccess = async (
    method: string,
    paid: number,
    meta?: { beamChargeId?: string; beamLinkId?: string; omiseLinkId?: string; omiseChargeId?: string }
  ) => {
    if (payingRef.current) return;
    payingRef.current = true;
    try {
      // A CRM reward on the bill. Its baht are written onto the lines in
      // proportion (the POS only has line discounts), labelled so reports
      // can tell it from a shop promotion; its free item goes out with the
      // promotions' free items — off the bill, out of stock.
      const reward = loyalty.reward;
      const rewardLabel = reward ? `CRM · ${reward.title}` : "";
      const billLines = cart.filter((i) => !isFreeLine(i));
      const rewardShares = crmDiscount > 0
        ? spreadDiscount(
            billLines.map((i) => lineGross(i) - Math.min(i.discount || 0, lineGross(i))),
            crmDiscount,
          )
        : null;
      const crmFree =
        reward?.kind === "free" && loyalty.freePick
          ? [{
              product_id: loyalty.freePick.id,
              name: loyalty.freePick.name,
              qty: 1,
              discount_type_id: `crm:${reward.id}`,
              discount_label: rewardLabel,
            }]
          : [];
      const res = await apiFetch(`${API}/orders`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          // A line with add-ons goes back to its real product, its picks in
          // `add_ons` (lib/addOns `toOrderItem`).
          items: billLines.map(({ free_pick, auto_off, auto_asked, ...i }, k) =>
            toOrderItem(
              rewardShares && rewardShares[k] > 0
                ? {
                    ...i,
                    discount: Math.round(((i.discount || 0) + rewardShares[k]) * 100) / 100,
                    discount_type_id: `crm:${reward!.id}`,
                    discount_label: rewardLabel,
                  }
                : i,
            ),
          ),
          // A promotion's free items: not on the bill, only taken out of stock.
          // The line is keyed by a made-up id; the real product goes here.
          free_items: [
            ...cart.filter(isFreeLine).map((i) => ({
              product_id: i.real_product_id,
              name: i.name,
              qty: i.qty,
              discount_type_id: i.discount_type_id,
              discount_label: i.discount_label,
            })),
            ...crmFree,
          ],
          subtotal,
          discount_type: discountAmount > 0 ? "item" : "none",
          discount_value: 0,
          discount_amount: discountAmount,
          // ``total`` is the goods total; the backend adds VAT bookkeeping and,
          // for card payments, the processing fee + fee VAT to the grand total.
          total,
          payment_method: method,
          paid_amount: paid,
          change: Math.max(0, paid - total),
          source: "counter",
          staff: staff || "",
          customer_id: customer?.id,
          customer_name: customer?.name,
          // The voucher the customer had already redeemed on their own phone
          // (one per bill). The CRM *confirms* it when it files the sale; its
          // value is already in the lines and totals above.
          //
          // Omitted entirely when empty (JSON.stringify drops undefined), so a
          // branch outside the rollout posts the exact body it always did —
          // not the old body plus an empty list.
          crm_reward_ids: loyalty.selected.length ? loyalty.selected : undefined,
          beam_charge_id: meta?.beamChargeId || null,
          beam_link_id: meta?.beamLinkId || null,
          omise_link_id: meta?.omiseLinkId || null,
          omise_charge_id: meta?.omiseChargeId || null,
        }),
      });
      if (!res.ok) {
        // Reached only after the customer has paid, so a failed save means
        // money taken with no order recorded.  Throwing routes it to the catch
        // below, which tells both Sentry and the cashier — previously res.json()
        // ran regardless and the success modal showed an undefined order number.
        throw new Error(`Order save failed (HTTP ${res.status})`);
      }
      const order = await res.json();
      // The server is authoritative for the grand total (it adds the card fee
      // + VAT), so display its numbers rather than the local goods total.
      const grandTotal = Number(order.total) || total;
      const paidShown = Number(order.paid_amount) || paid;
      setShowPayment(false);
      setShowSuccess({
        order_number: order.order_number,
        total: grandTotal,
        paid: paidShown,
        change: Math.max(0, paidShown - grandTotal),
        method,
      });
      refreshBadges();

      // Fire-and-forget local print: if THIS tablet has a configured local
      // printer (USB/BT/LAN via Star SDK), print straight from the device.
      // Backend's own auto-print path is independent — they don't conflict.
      // The outcome is surfaced via printStatus → SuccessModal so the
      // cashier sees whether the receipt printed or got queued for retry.
      (async () => {
        try {
          const cfg = await loadLocalPrinterConfig();
          if (!cfg.enabled) return;     // no local printer → nothing to show
          setPrintStatus({ state: "printing" });
          const shopRes = await apiFetch(`${API}/settings`);
          const shop = shopRes.ok ? await shopRes.json() : {};
          // Settings.branch is a shop-wide string default ("Main"), not
          // the cashier's actually-selected branch.  Override with the
          // active branch so receipts carry the correct location.
          if (activeBranchName) shop.branch = activeBranchName;
          // A line, then its add-ons indented under it (lib/addOns). A free
          // line prints "ฟรี" where its amount would be.
          const slipLines = (c: (typeof cart)[number]) => [
            {
              name: c.name,
              qty: c.qty,
              price: isFreeLine(c) ? 0 : c.price,
              ...(isFreeLine(c) ? { free: true } : {}),
            },
            ...addOnSlipLines(c),
          ];
          // The bill's free items — promotions' (dry ice included) and a CRM
          // reward's. On the customer slip only where the feed says
          // free_on_slip; otherwise it prints exactly as before.
          const crmFreeSlip = crmFree.map((f) => ({ name: f.name, qty: f.qty, price: 0, free: true }));
          const freeSlip = freeOnSlip
            ? [...cart.filter(isFreeLine).flatMap(slipLines), ...crmFreeSlip]
            : [];
          const receipt = {
            order_number: order.order_number,
            // Server-assigned, per branch per day.  Previously the receipt
            // derived this itself from the last two digits of the *global*
            // order number, which collided across branches and wrapped every
            // 100 sales — and it's the number the customer gets called by.
            queue_number: order.queue_number ?? undefined,
            source: order.receipt_order_type,
            // This branch's RD machine number; blank omits the POS ID line.
            branch_pos_id: order.branch_pos_id || "",
            items: [...cart.filter((c) => !isFreeLine(c)).flatMap(slipLines), ...freeSlip],
            subtotal,
            discount_amount: discountAmount,
            vat_amount: Number(order.vat_amount) || 0,
            processing_fee: Number(order.processing_fee) || 0,
            processing_fee_vat: Number(order.processing_fee_vat) || 0,
            total: grandTotal,
            payment_method: method,
            paid_amount: paidShown,
            change: Math.max(0, paidShown - grandTotal),
            created_at_local: new Date().toLocaleString("en-GB"),
            staff: staff || "",
          };
          const results = [await printReceipt(cfg, receipt, shop)];
          // High-volume branches get the packer's copy as well, the same as a
          // self-order.  It always lists the free items, because they have to
          // go in the bag; marked "ฟรี" only where the feed says free_on_slip
          // (test branches) — elsewhere it prints exactly as before (฿0.00).
          const packerLine = (l: { name: string; qty: number; price: number; addon?: true; free?: boolean }) => {
            if (freeOnSlip) return l;
            const { free: _free, ...rest } = l;
            return rest;
          };
          if (highVolumeBranch) {
            const packerCfg = await loadPackerPrinterConfig();
            results.push(await printReceipt(
              printerForSlip("packer", cfg, packerCfg),
              {
                ...receipt,
                doc_type: "packer" as const,
                items: [...cart.flatMap(slipLines), ...crmFreeSlip].map(packerLine),
              },
              shop,
            ));
          }
          // useStarPrinter enqueues the job on failure, so "not ok" means
          // queued-for-retry, not dropped.
          const failed = results.find((r) => !r.ok);
          setPrintStatus(
            failed && !failed.ok ? { state: "queued", error: failed.error } : { state: "printed" },
          );
        } catch (printErr: any) {
          console.warn("local print failed", printErr);
          setPrintStatus({ state: "queued", error: printErr?.message || String(printErr) });
        }
      })();
    } catch (e) {
      // The sale already happened — cash is in the drawer or the card/QR charge
      // is captured — but the order never made it to the backend.  console.error
      // is invisible on a tablet, so this used to lose the order silently.
      Sentry.captureException(e, {
        level: "fatal",
        tags: { flow: "checkout", payment_method: method },
        extra: {
          paid,
          goods_total: total,
          item_count: cart.length,
          branch: activeBranchName,
          staff: staff || "",
          ...meta,
        },
      });
      // Keep the cart intact: the cashier can retry the save once the network
      // is back, and clearing it would destroy the only record of the sale.
      showAlert(
        tr("pos.order_not_saved"),
        tr("pos.order_not_saved_body") + "\n\n" + tr("pos.order_not_saved_action"),
      );
    } finally {
      // Released on failure too, so the cashier can retry the save.
      payingRef.current = false;
    }
  };

  const parkCurrentOrder = async () => {
    if (cart.length === 0) return;
    // `name`, not `label` — the backend's ParkedOrderSerializer requires
    // `name` and has no `subtotal` field, so sending either of the old keys
    // made every park attempt fail its validation with HTTP 400.  Clearing
    // the cart unconditionally afterwards meant the cashier lost the order
    // outright: the modal closed as if it had saved, and there was nothing
    // to retrieve.
    const res = await apiFetch(`${API}/parked-orders`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: `Order ${new Date().toLocaleTimeString().slice(0, 5)}`,
        items: cart,
      }),
    });
    if (!res.ok) {
      showAlert(tr("pos.couldnt_park_order"), tr("pos.please_try_again"));
      return;
    }
    clearCart();
    setShowParked(false);
    refreshBadges();
  };

  // A product card is flex:1, so a lone item on the last row stretches to the
  // full grid width. Pad the row out with invisible cards to hold the shape.
  const gridData = useMemo(() => {
    const rem = filteredProducts.length % gridCols;
    if (filteredProducts.length === 0 || rem === 0) return filteredProducts;
    return [
      ...filteredProducts,
      ...Array.from({ length: gridCols - rem }, (_, i) => ({
        id: `__pad_${i}`,
        __pad: true,
      })),
    ] as Product[];
  }, [filteredProducts, gridCols]);

  if (loading) {
    return (
      <View style={[styles.root, { alignItems: "center", justifyContent: "center" }]}>
        <ActivityIndicator color={C.brand} size="large" />
      </View>
    );
  }

  if (!authLoaded) {
    // Don't render with empty staff/role/branch — flashes the wrong state and
    // the data fetches below would have nothing meaningful to display anyway.
    return (
      <SafeAreaView style={styles.root} edges={["top", "bottom"]}>
        <View style={{ flex: 1, alignItems: "center", justifyContent: "center" }}>
          <ActivityIndicator color={C.brand} />
        </View>
      </SafeAreaView>
    );
  }

  // Navigation is identical on every screen; only what a key *means* differs.
  // Here "shop" is already the current screen, so it just closes the drawer.
  const navProps = {
    badges: { transactions: refundDue.count },
    staff: staff || "Admin",
    role: role || "",
    branchName: activeBranchName || undefined,
    activeKey: "shop",
    onNavigate: (key: string) => {
      setSidebarOpen(false);
      if (key === "shop") return; // already here
      router.push({
        pathname: "/admin",
        params: {
          staff: staff || "Admin",
          role: role || "",
          branch_id: activeBranchId,
          branch_name: activeBranchName,
          section: key,
        },
      });
    },
    onLogout: async () => {
      setSidebarOpen(false);
      // Full logout: backend session + in-memory token + AsyncStorage.
      // Just clearing the in-memory token leaves AUTH_KEY on disk, so
      // index.tsx's /auth/me check succeeds and bounces back to /pos.
      await doLogout();
      router.replace("/");
    },
  };

  // The four things a cashier reaches for that aren't a product. On the tablet
  // they get the action bar under the grid; on phone they ride the top bar as
  // icons, because 88px of tiles would cost a row of products.
  const actions = [
    {
      icon: "person-outline",
      label: tr("common.customer"),
      short: tr("common.customer"),
      onPress: () => setShowCustomer(true),
      testId: "toolbar-customer",
    },
    {
      icon: "bookmark-outline",
      label: tr("pos.hold_sale"),
      short: tr("pos.hold_sale"),
      badge: parkedCount,
      onPress: () => setShowParked(true),
      testId: "toolbar-parked",
    },
    // Order Hub button — switched off with the hub itself.
    // {
    //   icon: "globe-outline",
    //   label: tr("pos.online_orders"),
    //   short: tr("common.orders"),
    //   badge: orderHubCount,
    //   onPress: () => setShowOrderHub(true),
    //   testId: "toolbar-order-hub",
    // },
    {
      icon: "albums-outline",
      label: tr("pos.cash_drawer"),
      short: tr("common.cash"),
      onPress: () => navProps.onNavigate("drawer"),
      testId: "toolbar-drawer",
    },
  ];

  const productGrid = (
    <FlatList
      key={`grid-${gridCols}`}
      data={gridData}
      keyExtractor={(i) => i.id}
      numColumns={gridCols}
      contentContainerStyle={styles.gridContent}
      columnWrapperStyle={{ gap: 16 }}
      showsVerticalScrollIndicator={false}
      refreshControl={
        <RefreshControl
          refreshing={refreshing}
          onRefresh={onRefresh}
          colors={[C.brand]}
          tintColor={C.brand}
        />
      }
      ItemSeparatorComponent={() => <View style={{ height: 16 }} />}
      ListEmptyComponent={
        <Empty
          icon="search-outline"
          title={tr("common.no_products_here")}
          note={
            search.trim()
              ? tr("pos.nothing_matches_that_search_check_the")
              : tr("pos.this_category_has_no_products_yet")
          }
        />
      }
      renderItem={({ item }) =>
        (item as any).__pad ? (
          <View style={{ flex: 1 }} />
        ) : (
          <ProductCard item={item} onPress={() => addToCart(item)} />
        )
      }
    />
  );

  if (readOnly) {
    return (
      <AppShell
        nav={navProps}
        drawerOpen={sidebarOpen}
        onDrawerChange={setSidebarOpen}
        railCollapsed={railCollapsed}
        onToggleRail={toggleRail}
        testID="pos-screen"
      >
        <StatusBar style="dark" />
        {/* The burger is the only way into the menu on a phone (and folds
            the rail on a tablet), so the notice keeps the top bar. */}
        <TopBar
          title={tr("nav.sale")}
          subtitle={activeBranchName || undefined}
          onMenu={() => (isWide ? toggleRail() : setSidebarOpen(true))}
          menuOpen={isWide ? !railCollapsed : sidebarOpen}
        />
        <View style={styles.readOnlyWrap} testID="pos-read-only">
          <View style={styles.readOnlyCard}>
            <Ionicons name="print-outline" size={44} color={C.brand} />
            <Text style={styles.readOnlyTitle}>{tr("read_only.panel_title")}</Text>
            <Text style={styles.readOnlyBody}>{tr("read_only.panel_body")}</Text>
            <Text style={styles.readOnlyHint}>{tr("read_only.panel_printer")}</Text>
            {queuedPrints > 0 && (
              <Btn
                label={tr("pos.n_queued", { count: queuedPrints }) + " · " + tr("pos.print_now")}
                icon="print-outline"
                onPress={async () => {
                  await retryQueuedNow();
                  const jobs = await listJobs().catch(() => []);
                  setQueuedPrints(jobs.length);
                }}
                testID="read-only-print-now"
              />
            )}
          </View>
        </View>
      </AppShell>
    );
  }

  return (
    <AppShell
      nav={navProps}
      drawerOpen={sidebarOpen}
      onDrawerChange={setSidebarOpen}
      railCollapsed={railCollapsed}
      onToggleRail={toggleRail}
      testID="pos-screen"
    >
      <StatusBar style="dark" />

      {/* ============ TOP BAR ============ */}
      <TopBar
        onMenu={() => (isWide ? toggleRail() : setSidebarOpen(true))}
        menuOpen={isWide ? !railCollapsed : sidebarOpen}
        search={
          <SearchField
            rounded
            height={isWide ? 52 : 44}
            value={search}
            onChangeText={setSearch}
            placeholder={
              isWide ? tr("pos.search_products_by_name_or_thai") : tr("pos.search_products")
            }
            testID="product-search"
          />
        }
        actions={
          isWide ? (
            // The right of the bar carries state the cashier would otherwise
            // only discover at the worst moment: no open shift, or receipts
            // that failed to print. Both are actionable, so both are buttons.
            <>
              {queuedPrints > 0 && (
                <TouchableOpacity
                  style={styles.statusPill}
                  onPress={() =>
                    showAlert(
                      tr("pos.receipts_waiting_to_print", { count: queuedPrints }),
                      tr("pos.the_printer_was_unreachable_so_these"),
                      [
                        { text: tr("dialog.cancel"), style: "cancel" },
                        {
                          text: tr("pos.print_now"),
                          onPress: async () => {
                            await retryQueuedNow();
                            const jobs = await listJobs().catch(() => []);
                            setQueuedPrints(jobs.length);
                          },
                        },
                      ],
                    )
                  }
                  testID="status-print-queue"
                >
                  <Ionicons name="print-outline" size={16} color={C.warnDark} />
                  <Text style={[styles.statusText, { color: C.warnDark }]}>
                    {tr("pos.n_queued", { count: queuedPrints })}
                  </Text>
                </TouchableOpacity>
              )}

              {shiftOpen === false ? (
                <TouchableOpacity
                  style={[styles.statusPill, { backgroundColor: C.warnTint }]}
                  onPress={() => setShowOpenShift(true)}
                  testID="status-shift"
                >
                  <Ionicons name="lock-closed-outline" size={16} color={C.warnDark} />
                  <Text style={[styles.statusText, { color: C.warnDark }]}>
                    {tr("pos.no_shift_open")}
                  </Text>
                </TouchableOpacity>
              ) : shiftOpen === true ? (
                <View style={[styles.statusPill, { backgroundColor: C.okTint }]}>
                  <View style={styles.statusDot} />
                  <Text style={[styles.statusText, { color: C.okDark }]}>
                    {tr("pos.shift_open")}
                  </Text>
                </View>
              ) : null}

              <Money style={styles.topClock}>
                {`${String(clock.getHours()).padStart(2, "0")}:${String(clock.getMinutes()).padStart(2, "0")}`}
              </Money>
            </>
          ) : (
            <>
              {actions.map((a) => (
                <ToolbarIcon
                  key={a.testId}
                  icon={a.icon}
                  label={a.label}
                  badge={a.badge}
                  onPress={a.onPress}
                  testId={a.testId}
                  compact
                />
              ))}
            </>
          )
        }
      />

      {/* ============ MAIN LAYOUT ============ */}
      <View style={{ flex: 1, minHeight: 0 }}>
        <View style={styles.saleBody}>
          <View style={styles.saleLeft}>
            <View style={styles.saleCols}>
              {/* Categories: a column on the tablet, where there is room to
                  show the Thai name and a count; a strip on phone. */}
              {L.showCat ? (
                <ScrollView
                  style={[styles.catCol, { width: L.cat }]}
                  contentContainerStyle={{ gap: 2 }}
                  showsVerticalScrollIndicator={false}
                  testID="category-rail"
                >
                  <CatRow
                    label={tr("pos.all_products")}
                    emoji="▦"
                    count={products.length}
                    active={activeCat === "all" && !search.trim()}
                    onPress={() => {
                      setActiveCat("all");
                      setSearch("");
                    }}
                    testId="cat-all"
                  />
                  <CatRow
                    label={tr("pos.favorites")}
                    emoji="★"
                    count={catCounts.favorite}
                    active={activeCat === "favorite" && !search.trim()}
                    onPress={() => {
                      setActiveCat("favorite");
                      setSearch("");
                    }}
                    testId="cat-favorite"
                  />
                  {categories
                    .filter((c) => c.name !== "Favorite")
                    .map((c) => (
                      <CatRow
                        key={c.id}
                        label={c.name}
                        sub={c.name_th}
                        color={c.color}
                        count={catCounts[c.id] || 0}
                        active={activeCat === c.id && !search.trim()}
                        onPress={() => {
                          setActiveCat(c.id);
                          setSearch("");
                        }}
                        testId={`cat-${c.id}`}
                      />
                    ))}
                </ScrollView>
              ) : null}

              <View style={styles.prodCol}>
                {L.showCat ? (
                  <View style={styles.prodHead}>
                    <Text style={styles.prodHeadTitle} numberOfLines={1}>
                      {activeCatName}
                    </Text>
                    <View style={{ flex: 1 }} />
                    <Text style={styles.prodHeadCount}>
                      {filteredProducts.length}{" "}
                      {filteredProducts.length === 1 ? tr("common.item") : tr("common.items")}
                    </Text>
                  </View>
                ) : (
                  <ScrollView
                    horizontal
                    showsHorizontalScrollIndicator={false}
                    style={styles.catStrip}
                    contentContainerStyle={{
                      paddingHorizontal: 12,
                      gap: 8,
                      alignItems: "center",
                    }}
                    testID="category-rail"
                  >
                    <CatChip
                      label={tr("pos.all_products")}
                      active={activeCat === "all"}
                      onPress={() => {
                        setActiveCat("all");
                        setSearch("");
                      }}
                      testId="cat-all"
                    />
                    <CatChip
                      label={tr("pos.favorites")}
                      active={activeCat === "favorite"}
                      onPress={() => {
                        setActiveCat("favorite");
                        setSearch("");
                      }}
                      testId="cat-favorite"
                    />
                    {categories
                      .filter((c) => c.name !== "Favorite")
                      .map((c) => (
                        <CatChip
                          key={c.id}
                          label={c.name}
                          active={activeCat === c.id}
                          onPress={() => {
                            setActiveCat(c.id);
                            setSearch("");
                          }}
                          testId={`cat-${c.id}`}
                        />
                      ))}
                  </ScrollView>
                )}

                <SuggestionStrip items={suggestions} onAdd={addSuggestion} />

                {productGrid}
              </View>
            </View>

            {/* Action bar — tablet only; the phone carries these in the bar. */}
            {isWide && (
              <View style={[styles.actionBar, { height: L.actionBar }]}>
                {actions.map((a) => (
                  <TouchableOpacity
                    key={a.testId}
                    style={styles.act}
                    onPress={a.onPress}
                    activeOpacity={0.8}
                    testID={a.testId}
                  >
                    <Ionicons name={a.icon as any} size={L.tight ? 20 : 22} color={C.ink2} />
                    <Text
                      style={[styles.actText, L.tight && { fontSize: 13.5 }]}
                      numberOfLines={1}
                    >
                      {L.tight ? a.short : a.label}
                    </Text>
                    {!!a.badge && a.badge > 0 && (
                      <View style={styles.actBadge}>
                        <Text style={styles.actBadgeText}>{a.badge}</Text>
                      </View>
                    )}
                  </TouchableOpacity>
                ))}
              </View>
            )}
          </View>

          {/* Order panel — right-hand column on the tablet, per the design;
              on phone it collapses into the sheet behind the cart button. */}
          {isWide && (
            <CartSidebar
              width={L.cart}
              cart={cart}
              customer={customer}
              loyalty={loyalty}
              crmDiscount={crmDiscount}
              shopPromotionOn={shopPromotionOn}
              subtotal={subtotal}
              discountAmount={discountAmount}
              roundingAdj={roundingAdj}
              total={total}
              cartCount={cartCount}
              onClear={clearCart}
              onRemoveCustomer={() => setCustomer(null)}
              onPickCustomer={() => setShowCustomer(true)}
              onPay={() => startPayment()}
              onPickFreeItem={() => setShowFreePick(true)}
              onInc={(pid) => updateQty(pid, 1)}
              onDec={(pid) => updateQty(pid, -1)}
              onRemove={removeItem}
              onEdit={openItemEditor}
            />
          )}
        </View>

        {/* Phone: the order rides in a bottom sheet behind this button. */}
        {!isWide && cart.length > 0 && (
          <TouchableOpacity
            style={styles.fabCart}
            onPress={() => setShowCart(true)}
            testID="fab-cart"
          >
            <View style={styles.fabLeft}>
              <MaterialCommunityIcons name="cart" size={22} color={C.surface} />
              <View style={styles.fabBadge}>
                <Text style={styles.fabBadgeText}>{cartCount}</Text>
              </View>
            </View>
            <View style={styles.fabMid}>
              {/* Who the sale is for, on the one control the cashier is
                  already looking at. The customer chip lives inside the cart
                  sheet, so on a phone-width layout nothing on the sale screen
                  said a customer had been picked — the caption this replaces
                  only labelled a figure that is unmistakable anyway. */}
              {customer ? (
                <View style={styles.fabCust}>
                  <Ionicons name="person" size={11} color="rgba(255,255,255,0.85)" />
                  <Text style={styles.fabCustName} numberOfLines={1}>
                    {customer.name}
                  </Text>
                </View>
              ) : (
                <Text style={styles.fabTotalLabel}>{tr("common.total")}</Text>
              )}
              <Text style={styles.fabTotal}>{THB(total)}</Text>
            </View>
            <View style={styles.fabRight}>
              <Text style={styles.fabView}>{tr("pos.checkout")}</Text>
              <Ionicons name="chevron-up" size={18} color={C.surface} />
            </View>
          </TouchableOpacity>
        )}

        {/* Selling gate — blocks the grid/cart until a shift is open. The top
            bar (and its rail → admin) stays reachable above this. */}
        {shiftOpen === false && (
          <View style={styles.shiftGate} testID="shift-gate">
            <View style={styles.shiftGateCard}>
              <View style={styles.shiftGateIcon}>
                <Ionicons name="lock-closed-outline" size={32} color={C.brand} />
              </View>
              <Text style={styles.shiftGateText}>{tr("pos.open_shift_to_continue")}</Text>
              <Text style={styles.shiftGateNote}>
                {tr("pos.count_the_drawer_first_the_figure")}
              </Text>
              <Btn
                label={tr("pos.open_shift")}
                variant="blue"
                icon="play-outline"
                height={56}
                style={{ marginTop: 20, alignSelf: "stretch" }}
                onPress={() => setShowOpenShift(true)}
                testID="gate-open-shift"
              />
            </View>
          </View>
        )}
      </View>

      {/* Open Shift dialog (from the selling gate) */}
      <Modal visible={showOpenShift} transparent animationType="fade" onRequestClose={() => setShowOpenShift(false)}>
        <View style={styles.gateModalOverlay}>
          <View style={styles.gateModal}>
            <View style={styles.gateModalHead}>
              <TouchableOpacity onPress={() => setShowOpenShift(false)}><Ionicons name="close" size={24} color={C.ink2} /></TouchableOpacity>
              <Text style={styles.gateModalTitle}>{tr("common.open_shift")}</Text><View style={{ width: 24 }} />
            </View>
            <View style={{ padding: 20, gap: 12 }}>
              <Text style={styles.gateModalLabel}>{tr("common.start_cash_in_drawer_thb")}</Text>
              <TextInput
                style={styles.gateModalInput}
                value={startCash}
                onChangeText={setStartCash}
                keyboardType="decimal-pad"
                placeholder="0.00"
                selectTextOnFocus
                testID="gate-start-cash"
              />
              <TouchableOpacity
                style={[styles.shiftGateBtn, openingShift && { opacity: 0.6 }]}
                onPress={openShift}
                disabled={openingShift}
                testID="gate-confirm-open"
              >
                <Text style={styles.shiftGateBtnText}>{openingShift ? tr("pos.opening") : tr("pos.open_shift_2")}</Text>
              </TouchableOpacity>
            </View>
          </View>
        </View>
      </Modal>

      {/* Mobile cart modal */}
      <Modal
        visible={showCart && !isWide}
        transparent
        animationType="slide"
        onRequestClose={() => setShowCart(false)}
      >
        <View style={styles.cartSheetOverlay}>
          <TouchableOpacity style={StyleSheet.absoluteFill} onPress={() => setShowCart(false)} />
          <View style={[styles.cartSheet, { paddingBottom: Math.max(insets.bottom, 12) + 12 }]}>
            <View style={styles.cartSheetHandle} />
            <View style={styles.cartSheetHeader}>
              <Text style={styles.cartSheetTitle}>{tr("pos.current_order")}</Text>
              <TouchableOpacity onPress={() => setShowCart(false)}>
                <Ionicons name="close" size={24} color={C.ink2} />
              </TouchableOpacity>
            </View>
            <CartSidebar
              cart={cart}
              customer={customer}
              loyalty={loyalty}
              crmDiscount={crmDiscount}
              shopPromotionOn={shopPromotionOn}
              subtotal={subtotal}
              discountAmount={discountAmount}
              roundingAdj={roundingAdj}
              total={total}
              cartCount={cartCount}
              onClear={() => {
                clearCart();
                setShowCart(false);
              }}
              onRemoveCustomer={() => setCustomer(null)}
              // The sheet closes first. Two native modals stacked on Android
              // is a coin toss over which one is actually on top, and a picker
              // that opens behind the sheet reads as a dead button. The cart
              // button now names the customer, so the choice is confirmed on
              // the screen this drops back to.
              onPickCustomer={() => {
                setShowCart(false);
                setShowCustomer(true);
              }}
              // The sheet has to close before the payment modal opens — see
              // the note on onPickCustomer above — but only once the bill has
              // actually passed, or the sheet closes on a refusal.
              onPay={() => startPayment(() => setShowCart(false))}
              // Closes the sheet first, for the same reason as onPickCustomer.
              onPickFreeItem={() => {
                setShowCart(false);
                setShowFreePick(true);
              }}
              onInc={(pid) => updateQty(pid, 1)}
              onDec={(pid) => updateQty(pid, -1)}
              onRemove={removeItem}
              onEdit={openItemEditor}
              embedded
            />
          </View>
        </View>
      </Modal>

      {/* ============ MODALS ============ */}
      <PaymentModal
        visible={showPayment}
        total={total}
        itemsCount={cart.length}
        cartCount={cartCount}
        basket={cart.flatMap((i) => [
          { product: i.name, quantity: i.qty },
          ...addOnSlipLines(i).map((a) => ({ product: `+ ${a.name}`, quantity: a.qty })),
        ])}
        onClose={() => setShowPayment(false)}
        onPay={handlePaySuccess}
      />
      {addOnPick ? (
        <AddOnPickerModal
          pick={addOnPick}
          onClose={() => setAddOnPick(null)}
          onConfirm={(picks) => {
            const p = addOnPick;
            setAddOnPick(null);
            if (p.line) replaceAddOns(p.line, picks);
            else addToCart(p.product, { suggested: p.suggested, addOns: picks });
          }}
        />
      ) : null}
      <CartItemModal
        item={editItem}
        presets={discountPresets}
        cart={cart}
        addOnCats={editItem ? addOnsByProduct.get(baseProductId(editItem)) : undefined}
        onEditAddOns={(line) => {
          const cats = addOnsByProduct.get(baseProductId(line));
          if (!cats?.length) return;
          setEditItem(null);
          setAddOnPick({
            product: { id: baseProductId(line), name: line.name, price: line.price } as Product,
            cats,
            line,
          });
        }}
        onClose={() => setEditItem(null)}
        onSave={(pid, qty, discount, choice, auto) => {
          applyItemEdit(pid, qty, discount, choice, auto);
          setEditItem(null);
        }}
        onRemove={(pid) => {
          removeItem(pid);
          setEditItem(null);
        }}
      />
      <FreeItemPicker
        visible={showFreePick && !!loyalty.reward && loyalty.reward.kind === "free"}
        title={loyalty.reward?.title || ""}
        products={products}
        categories={categories}
        onPick={(p) => {
          loyalty.setFreePick(p);
          setShowFreePick(false);
        }}
        onClose={() => {
          setShowFreePick(false);
          // No product, no free item: take the reward back off.
          if (loyalty.reward?.kind === "free" && !loyalty.freePick) {
            loyalty.toggle(loyalty.reward.id);
          }
        }}
      />
      <CustomerModal
        visible={showCustomer}
        onClose={() => setShowCustomer(false)}
        onSelect={(c) => {
          setCustomer(c);
          setShowCustomer(false);
        }}
      />
      {/* <OrderHubModal
        visible={showOrderHub}
        onClose={() => {
          setShowOrderHub(false);
          refreshBadges();
        }}
      /> */}
      <ParkedOrdersModal
        visible={showParked}
        onClose={() => setShowParked(false)}
        currentCart={cart}
        onPark={parkCurrentOrder}
        onRetrieve={(items) => {
          // Decided when the order was rung up: never asked again.
          const autoIds = (presetsRef.current || []).filter(isAuto).map((p) => p.id);
          commitCart(() =>
            items.map((i) => (isFreeLine(i) ? i : { ...i, ...autoAnswers(i, autoIds, i.auto_off || []) })),
          );
          setShowParked(false);
        }}
      />
      <SuccessModal
        data={showSuccess}
        printStatus={printStatus}
        onClose={() => {
          setShowSuccess(null);
          setPrintStatus(null);
          clearCart();
        }}
      />
      {/* The rail handles its own drawer on phone — see AppShell. */}

    </AppShell>
  );
}

// ---------- Sub components ----------
function ToolbarIcon({
  icon,
  label,
  onPress,
  badge,
  testId,
  disabled,
  compact,
}: {
  icon: any;
  label: string;
  onPress: () => void;
  badge?: number;
  testId: string;
  disabled?: boolean;
  compact?: boolean;
}) {
  return (
    <TouchableOpacity
      style={[
        styles.tbItem,
        compact && styles.tbItemCompact,
        disabled && { opacity: 0.4 },
      ]}
      onPress={onPress}
      disabled={disabled}
      testID={testId}
    >
      <View>
        <Ionicons name={icon} size={compact ? 20 : 22} color={C.ink} />
        {badge && badge > 0 ? (
          <View style={styles.badge}>
            <Text style={styles.badgeText}>{badge}</Text>
          </View>
        ) : null}
      </View>
      {!compact && <Text style={styles.tbLabel}>{label}</Text>}
    </TouchableOpacity>
  );
}

// Phone-width category chip. The tablet uses CatRow instead — a horizontal
// strip on a 195px-narrower screen would hide most of the categories.
function CatChip({
  label,
  active,
  onPress,
  testId,
}: {
  label: string;
  active: boolean;
  onPress: () => void;
  testId: string;
}) {
  return (
    <TouchableOpacity
      style={[styles.catChip, active && styles.catChipActive]}
      onPress={onPress}
      testID={testId}
    >
      <Text
        style={[styles.catChipText, active && styles.catChipTextActive]}
        numberOfLines={1}
      >
        {label}
      </Text>
    </TouchableOpacity>
  );
}

// Tablet category row. Carries the Thai name and a count, so choosing a
// category is a decision made before the grid redraws rather than after.
function CatRow({
  label,
  sub,
  emoji,
  color,
  count,
  active,
  onPress,
  testId,
}: {
  label: string;
  sub?: string;
  emoji?: string;
  color?: string;
  count?: number;
  active: boolean;
  onPress: () => void;
  testId: string;
}) {
  return (
    <TouchableOpacity
      style={[styles.catRow, active && styles.catRowActive]}
      onPress={onPress}
      activeOpacity={0.8}
      testID={testId}
    >
      {emoji ? (
        <Text style={[styles.catEmoji, active && { color: C.brand }]}>
          {emoji}
        </Text>
      ) : (
        <View
          style={[
            styles.catDot,
            { backgroundColor: color || C.lineStrong },
          ]}
        />
      )}
      <View style={{ flex: 1, minWidth: 0 }}>
        <Text
          style={[styles.catRowText, active && styles.catRowTextActive]}
          numberOfLines={1}
        >
          {label}
        </Text>
        {!!sub && (
          <Text style={styles.catRowSub} numberOfLines={1}>
            {sub}
          </Text>
        )}
      </View>
      {count !== undefined && (
        <Money style={[styles.catCount, active && { color: C.brand }]}>
          {count}
        </Money>
      )}
    </TouchableOpacity>
  );
}

// Product tile. Image block on top, names below, price and an explicit add
// button in the footer — the whole card is still tappable, but the blue
// button tells a new cashier where to aim.
function ProductCard({
  item,
  onPress,
}: {
  item: Product;
  onPress: () => void;
}) {
  useT(); // re-render this screen when the language changes
  const img = item.image_base64 || item.image_url;
  return (
    <TouchableOpacity
      style={styles.pcard}
      onPress={onPress}
      activeOpacity={0.85}
      testID={`product-${item.id}`}
    >
      <View style={styles.pimg}>
        {img ? (
          <Image source={{ uri: img }} style={styles.pimgPhoto} />
        ) : (
          <Ionicons name="cafe-outline" size={38} color={C.ink3} />
        )}
      </View>
      {item.is_favorite && (
        <View style={styles.pbadge}>
          <Tag tone="low" icon="star">{tr("common.favorite")}</Tag>
        </View>
      )}
      <Text style={styles.pname} numberOfLines={2}>
        {item.name}
      </Text>
      {!!item.name_th && (
        <Text style={styles.pnameTh} numberOfLines={1}>
          {item.name_th}
        </Text>
      )}
      <View style={styles.pfoot}>
        <Money style={styles.pprice}>{THB(item.price)}</Money>
        <View style={styles.padd}>
          <Ionicons name="add" size={20} color={C.surface} />
        </View>
      </View>
    </TouchableOpacity>
  );
}

// ---------- Loyalty (CRM points + rewards) ----------
/**
 * The chosen customer's loyalty standing, under their chip in the cart.
 *
 * Renders nothing at all unless the branch is in the rollout and the customer
 * has a phone number on file — so on every other till this is invisible and
 * the cart is exactly what it was.
 *
 * One reward per bill, and ticking it puts it on the bill (see CrmRewardRow):
 * baht or per cent off, or a free item the cashier picks. It cannot be ticked
 * while a shop promotion is on the bill. The CRM confirms the voucher when the
 * order is filed. Rewards the customer is merely *holding*
 * can only be redeemed by them, so they are shown without a control — the CRM
 * ignores those ids silently, and a toggle that did nothing would read as a
 * broken till.
 */
function LoyaltyPanel({
  loyalty,
  orderTotal,
  shopPromotionOn,
  onPickFreeItem,
  inScroller,
}: {
  loyalty: Loyalty;
  /** The bill before any discount. Some rewards cannot be spent below a
   *  minimum (checked on this, before the reward comes off), and the cashier
   *  has to be told before they hand one over. */
  orderTotal: number;
  /** A shop promotion is on the bill: one promotion per bill, so no reward. */
  shopPromotionOn: boolean;
  /** Opens the product picker once a free-item reward is ticked. */
  onPickFreeItem: () => void;
  /** The panel already sits in a list that scrolls. Its own bounded scroller
   *  then buys nothing and costs a nested gesture surface, so the rewards
   *  render at full height and the list underneath does the scrolling. */
  inScroller?: boolean;
}) {
  useT(); // re-render this screen when the language changes
  const { state, selected, toggle, refresh, refreshing, openViewer, viewerOpening } =
    loyalty;
  // A phone in landscape gives the sheet barely 300pt to work with, so a flat
  // cap that is comfortable in portrait still buries the Checkout button there.
  // Take whichever is smaller.
  const { height: winH } = useWindowDimensions();
  const rewardListMax = Math.min(176, Math.round(winH * 0.22));

  // Null until the cashier opens or closes the list themselves; until then the
  // rewards open on their own when there is something to act on. The customer
  // redeemed that voucher on their phone and is standing at the counter
  // expecting it — a collapsed row is exactly how it gets missed. Once they
  // have made a choice it sticks, which is why this is an override and not a
  // state synced from the rewards.
  const [openChoice, setOpenChoice] = useState<boolean | null>(null);

  const rewards = state.status === "ready" ? state.rewards : [];
  const redeemable = rewards.filter((r) => r.redeemable).length;
  // Auto-opening is right on a phone, where the sheet has room for the list and
  // the items both. The tablet cart column does not: its header, totals and pay
  // button leave about 190pt to split, so an open list would leave a single
  // clipped cart row. There the "n ready" pill carries the message instead and
  // one tap opens the list — the cashier still cannot miss that a voucher is
  // waiting, which is the whole point of opening it unasked.
  const open = openChoice ?? (redeemable > 0 && winH >= 780);

  if (state.status === "off") return null;

  if (state.status === "loading") {
    return (
      <View style={styles.loyaltyBox} testID="loyalty-loading">
        <ActivityIndicator size="small" color={C.ink3} />
        <Text style={styles.loyaltyMuted}>{tr("pos.loyalty_checking")}</Text>
      </View>
    );
  }

  if (state.status === "error") {
    return (
      <View style={styles.loyaltyBox} testID="loyalty-error">
        <Ionicons name="cloud-offline-outline" size={16} color={C.warn} />
        <Text style={[styles.loyaltyMuted, { flex: 1 }]}>{tr("pos.loyalty_unavailable")}</Text>
        <TouchableOpacity onPress={refresh} hitSlop={8} testID="loyalty-retry">
          <Text style={styles.loyaltyRetry}>{tr("pos.loyalty_retry")}</Text>
        </TouchableOpacity>
      </View>
    );
  }

  const { member } = state;

  // The till never signs anyone up: a phone the CRM does not know has no
  // points and no rewards on this bill, and the panel says so in one line.
  if (state.notMember) {
    return (
      <View style={styles.loyaltyBox} testID="loyalty-not-member">
        <MaterialCommunityIcons name="star-four-points-outline" size={15} color={C.ink3} />
        <Text style={[styles.loyaltyMuted, { flex: 1 }]}>{tr("pos.loyalty_not_member")}</Text>
        <TouchableOpacity onPress={refresh} disabled={refreshing} hitSlop={10}
                          testID="loyalty-refresh">
          {refreshing ? (
            <ActivityIndicator size="small" color={C.ink3} />
          ) : (
            <Ionicons name="refresh" size={16} color={C.brand} />
          )}
        </TouchableOpacity>
      </View>
    );
  }

  return (
    <View style={[styles.loyaltyBox, styles.loyaltyBoxCol]} testID="loyalty-panel">
      <View style={styles.loyaltyHead}>
        <MaterialCommunityIcons name="star-four-points-outline" size={15} color={C.accent} />
        <Text style={styles.loyaltyPoints}>
          {tr("pos.loyalty_points", { pts: member ? member.points_balance : "0" })}
        </Text>
        {/* Always rendered, even empty: it carries the flex that pushes the
            refresh control to the right-hand edge. */}
        <Text style={styles.loyaltyTier} numberOfLines={1}>{member?.tier || ""}</Text>
        {/* The customer often redeems on their phone *after* the cashier has
            already picked them, and this panel is a snapshot rather than a live
            feed — so without this the new voucher could never appear on the
            bill being rung up. Re-picking the customer would work but would
            throw away every tick already made. */}
        <TouchableOpacity
          onPress={refresh}
          disabled={refreshing}
          hitSlop={10}
          accessibilityLabel={tr("pos.loyalty_refresh")}
          testID="loyalty-refresh"
        >
          {refreshing ? (
            <ActivityIndicator size="small" color={C.ink3} />
          ) : (
            <Ionicons name="refresh" size={16} color={C.brand} />
          )}
        </TouchableOpacity>
      </View>

      {/* This panel is a summary and stays one. The customer's history, tier
          ladder and voucher wallet are already drawn by the CRM, and a
          customer asking "how many points do I have?" is better answered by
          being shown that page than by a second copy of it growing in the
          cart. The link is minted per tap and lives about fifteen minutes, so
          there is nothing here to go stale. */}
      <TouchableOpacity
        style={styles.loyaltyViewerRow}
        onPress={async () => {
          const result = await openViewer();
          // A customer who was never enrolled is not a fault and retrying
          // cannot fix it, so it is not worded as one.
          if (result === "not_a_member") {
            showAlert(
              tr("common.not_a_loyalty_member"),
              tr("common.not_a_loyalty_member_note"),
            );
          } else if (result === "failed") {
            showAlert(tr("common.couldnt_open_points_page"), tr("pos.please_try_again"));
          }
        }}
        disabled={viewerOpening}
        testID="loyalty-viewer"
      >
        <View style={styles.loyaltyViewerIcon}>
          {viewerOpening ? (
            <ActivityIndicator size="small" color={C.brand} />
          ) : (
            <Ionicons name="open-outline" size={14} color={C.brand} />
          )}
        </View>
        <Text style={styles.loyaltyViewerText}>{tr("common.view_points_page")}</Text>
      </TouchableOpacity>

      {rewards.length === 0 ? (
        <Text style={styles.loyaltyMuted}>{tr("pos.loyalty_no_rewards")}</Text>
      ) : (
        <>
          <TouchableOpacity
            style={styles.loyaltyToggleRow}
            onPress={() => setOpenChoice(!open)}
            testID="loyalty-rewards-toggle"
          >
            <Ionicons name={open ? "chevron-down" : "chevron-forward"} size={15} color={C.ink2} />
            <Text style={styles.loyaltyRewardsLabel}>
              {tr("pos.loyalty_rewards", { n: rewards.length })}
            </Text>
            {redeemable > 0 && (
              <View style={styles.loyaltyReadyPill}>
                <Text style={styles.loyaltyReadyText}>
                  {tr("pos.loyalty_ready", { n: redeemable })}
                </Text>
              </View>
            )}
          </TouchableOpacity>

          {open && (
            // A customer with a dozen vouchers used to push the totals and the
            // Checkout button clean off the bottom, and nothing scrolled, so
            // the sale could not be finished at all. Where this panel rides
            // inside the cart's own list that is solved for it; standalone it
            // still needs a bounded scroller of its own.
            <RewardList inScroller={inScroller} maxHeight={rewardListMax}>
              {rewards.map((r) => (
                <RewardRow
                  key={r.id}
                  reward={r}
                  checked={selected.includes(r.id)}
                  belowMinimum={!meetsMinimum(r, orderTotal)}
                  onToggle={() => {
                    // Unticking is always allowed: a bill that has dropped
                    // below the threshold is exactly when the cashier needs to
                    // be able to take the reward back off it.
                    if (selected.includes(r.id)) {
                      toggle(r.id);
                      return;
                    }
                    // One promotion per bill.
                    if (shopPromotionOn) {
                      showToast(tr("pos.one_promo_shop_on"));
                      return;
                    }
                    if (!meetsMinimum(r, orderTotal)) {
                      showToast(
                        tr("pos.reward_needs_minimum", {
                          amount: THB(r.min_order_amount ?? 0),
                        }),
                      );
                      return;
                    }
                    toggle(r.id); // replaces any other ticked reward
                    if (r.kind === "free") onPickFreeItem();
                  }}
                />
              ))}
            </RewardList>
          )}
        </>
      )}
    </View>
  );
}

/**
 * The rewards' scroll container — or no container at all, when the list this
 * panel sits in is already the thing that scrolls.
 */
function RewardList({
  inScroller,
  maxHeight,
  children,
}: {
  inScroller?: boolean;
  maxHeight: number;
  children: React.ReactNode;
}) {
  if (inScroller) {
    return (
      <View style={styles.loyaltyRewardListFlat} testID="loyalty-reward-list">
        {children}
      </View>
    );
  }
  return (
    <ScrollView
      style={[styles.loyaltyRewardList, { maxHeight }]}
      contentContainerStyle={styles.loyaltyRewardListInner}
      nestedScrollEnabled
      testID="loyalty-reward-list"
    >
      {children}
    </ScrollView>
  );
}

/**
 * One voucher. A redeemable one is a checkbox; a held one is a dimmed line
 * with a note saying whose move it is, because it is genuinely not the
 * cashier's.
 */
function RewardRow({
  reward,
  checked,
  belowMinimum,
  onToggle,
}: {
  reward: LoyaltyReward;
  checked: boolean;
  /** The bill has not reached this reward's minimum. Still rendered, and still
   *  tappable — the tap is what explains why it will not tick. */
  belowMinimum?: boolean;
  onToggle: () => void;
}) {
  if (!reward.redeemable) {
    return (
      <View style={[styles.rewardRow, styles.rewardRowHeld]} testID={`reward-held-${reward.id}`}>
        <Ionicons name="lock-closed-outline" size={14} color={C.ink3} />
        <View style={{ flex: 1 }}>
          <Text style={styles.rewardTitleHeld} numberOfLines={1}>{reward.title}</Text>
          <Text style={styles.rewardNote} numberOfLines={2}>{tr("pos.loyalty_held")}</Text>
        </View>
      </View>
    );
  }

  return (
    <TouchableOpacity
      style={[styles.rewardRow, belowMinimum && !checked && styles.rewardRowBlocked]}
      onPress={onToggle}
      testID={`reward-${reward.id}`}
      accessibilityRole="radio"
      accessibilityState={{ checked, disabled: belowMinimum && !checked }}
    >
      {/* A radio, not a checkbox: one reward per bill. */}
      <Ionicons
        name={checked ? "radio-button-on" : "radio-button-off"}
        size={18}
        color={checked ? C.brand : C.ink3}
      />
      <View style={{ flex: 1 }}>
        <Text style={styles.rewardTitle} numberOfLines={1}>{reward.title}</Text>
        {reward.min_order_amount != null ? (
          // The threshold outranks the marketing line here. A cashier scanning
          // the list needs to know which rewards this bill can actually take.
          <Text
            style={[styles.rewardNote, belowMinimum && styles.rewardNoteBlocked]}
            numberOfLines={1}
          >
            {tr("pos.reward_minimum", { amount: THB(reward.min_order_amount) })}
          </Text>
        ) : (
          !!reward.detail && (
            <Text style={styles.rewardNote} numberOfLines={2}>{reward.detail}</Text>
          )
        )}
      </View>
    </TouchableOpacity>
  );
}

/**
 * The ticked CRM reward as a line of the order, under the items. A baht or
 * per-cent reward shows what it takes off; a free item shows the product the
 * customer is taking (tap to pick or change it). The cross unticks the reward.
 */
function CrmRewardRow({
  reward,
  discount,
  freePick,
  onPickFreeItem,
  onRemove,
}: {
  reward: LoyaltyReward;
  discount: number;
  freePick: FreePick | null;
  onPickFreeItem: () => void;
  onRemove: () => void;
}) {
  useT();
  const free = reward.kind === "free";
  return (
    <View style={[styles.crow, styles.crmRewardRow]} testID="crm-reward-row">
      <MaterialCommunityIcons name="gift-outline" size={18} color={C.accent} />
      <TouchableOpacity
        style={styles.crowInfo}
        onPress={free ? onPickFreeItem : undefined}
        disabled={!free}
        testID="crm-reward-pick"
      >
        <Text style={styles.crowName} numberOfLines={2}>{reward.title}</Text>
        {free ? (
          <Text style={freePick ? styles.crowDisc : styles.rewardNoteBlocked} numberOfLines={1}>
            {freePick ? freePick.name : tr("pos.crm_pick_free_item")}
          </Text>
        ) : (
          <Text style={styles.crowUnit} numberOfLines={1}>{tr("pos.crm_reward")}</Text>
        )}
      </TouchableOpacity>
      <Money style={[styles.crowLine, { width: "auto", color: C.ok }]}>
        {free ? tr("pos.discount_free") : discount > 0 ? `−${THB(discount)}` : THB(0)}
      </Money>
      <TouchableOpacity onPress={onRemove} style={styles.crowRm} hitSlop={6}
                        testID="crm-reward-remove">
        <Ionicons name="close" size={17} color={C.ink3} />
      </TouchableOpacity>
    </View>
  );
}

/**
 * Pick the product a free-item CRM reward is taken as. The CRM names the item
 * only in words ("Free 1 of Small Cookie — pick your favourite flavour"), so
 * the cashier chooses it from the menu. Closing without a pick takes the
 * reward back off, so a free item never reaches the bill unnamed.
 */
function FreeItemPicker({
  visible,
  title,
  products,
  categories,
  onPick,
  onClose,
}: {
  visible: boolean;
  title: string;
  products: Product[];
  categories: Category[];
  onPick: (p: FreePick) => void;
  onClose: () => void;
}) {
  useT();
  const [q, setQ] = useState("");
  // "all" or a category id: the same chips as the product grid, so the
  // cashier can go straight to Cookies instead of scrolling past the cakes.
  const [cat, setCat] = useState("all");
  // The search and the category start fresh next time, whichever way this one ended.
  const reset = () => {
    setQ("");
    setCat("all");
  };
  const pick = (p: FreePick) => {
    reset();
    onPick(p);
  };
  const close = () => {
    reset();
    onClose();
  };
  // Only categories that have something to pick, in the backoffice order.
  const cats = useMemo(() => {
    const used = new Set(products.map((p) => p.category_id));
    return [...categories].filter((c) => used.has(c.id)).sort((a, b) => a.order - b.order);
  }, [categories, products]);
  const list = useMemo(() => {
    const s = q.trim().toLowerCase();
    return products.filter(
      (p) =>
        (cat === "all" || p.category_id === cat) &&
        (!s || p.name.toLowerCase().includes(s) || !!p.name_th?.includes(q.trim())),
    );
  }, [products, q, cat]);
  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={close}>
      <View style={styles.overlay}>
        <View style={styles.customerModal} testID="free-item-picker">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={close}>
              <Text style={styles.cancelText}>{tr("pos.cancel")}</Text>
            </TouchableOpacity>
            <Text style={styles.modalTitle} numberOfLines={1}>{title}</Text>
            <View style={{ width: 22 }} />
          </View>
          <View style={styles.searchBox}>
            <Ionicons name="search" size={18} color={C.ink3} />
            <TextInput
              placeholder={tr("common.search")}
              placeholderTextColor={C.ink3}
              style={styles.searchInput2}
              value={q}
              onChangeText={setQ}
              testID="free-item-search"
            />
          </View>
          {cats.length > 1 && (
            <ScrollView
              horizontal
              showsHorizontalScrollIndicator={false}
              style={{ flexGrow: 0 }}
              contentContainerStyle={styles.freePickCats}
              keyboardShouldPersistTaps="handled"
            >
              <CatChip
                label={tr("pos.all_products")}
                active={cat === "all"}
                onPress={() => setCat("all")}
                testId="free-item-cat-all"
              />
              {cats.map((c) => (
                <CatChip
                  key={c.id}
                  label={c.name}
                  active={cat === c.id}
                  onPress={() => setCat(c.id)}
                  testId={`free-item-cat-${c.id}`}
                />
              ))}
            </ScrollView>
          )}
          <FlatList
            data={list}
            keyExtractor={(p) => p.id}
            keyboardShouldPersistTaps="handled"
            ItemSeparatorComponent={() => <View style={styles.sep} />}
            renderItem={({ item }) => (
              <TouchableOpacity
                style={styles.custRow}
                onPress={() => pick({ id: item.id, name: item.name, price: item.price })}
                testID={`free-item-${item.id}`}
              >
                <View style={{ flex: 1 }}>
                  <Text style={styles.custRowName} numberOfLines={1}>{item.name}</Text>
                  <Text style={styles.custRowPhone}>{THB(item.price)}</Text>
                </View>
              </TouchableOpacity>
            )}
            ListEmptyComponent={
              <View style={styles.empty}>
                <Text style={styles.emptyText}>{tr("pos.no_products_found")}</Text>
              </View>
            }
          />
        </View>
      </View>
    </Modal>
  );
}

// Upsell strip — "goes well with the Latte they just ordered".
//
// Lives above the product grid rather than inside the cart, deliberately.  The
// cart column is the one part of the tablet layout that cannot scroll: a fixed
// head, a flex:1 item list, then fixed totals.  A 96px strip in there comes
// straight out of the visible cart lines, and on the phone the cart is a modal
// that is only open at checkout — the wrong moment to prompt.  Here it sits in
// the column the cashier is already looking at, and the grid just gets shorter.
//
// Renders nothing at all when there is nothing to suggest, so a cold branch or
// a failed fetch leaves the layout byte-identical.
function SuggestionStrip({
  items,
  onAdd,
}: {
  items: Suggestion[];
  onAdd: (s: Suggestion) => void;
}) {
  useT(); // re-render this screen when the language changes
  if (!items.length) return null;

  // One label for the whole strip, taken from the first chip: mixing "often
  // bought together" and "popular" per-chip is more words than a cashier
  // glancing sideways mid-sale can read.
  const lead = items[0];
  const heading =
    lead.reason === "often_together" && lead.because_name
      ? tr("pos.goes_well_with", { name: lead.because_name })
      : lead.reason === "popular"
        ? tr("pos.popular_here")
        : tr("pos.suggested");

  return (
    <View style={styles.sugWrap} testID="suggestion-strip">
      <View style={styles.sugHead}>
        <Ionicons name="sparkles-outline" size={14} color={C.ink2Soft} />
        <Text style={styles.sugHeadText} numberOfLines={1}>
          {heading}
        </Text>
      </View>
      <ScrollView
        horizontal
        showsHorizontalScrollIndicator={false}
        style={styles.sugStrip}
        contentContainerStyle={{ paddingHorizontal: 22, gap: 8, alignItems: "center" }}
      >
        {items.map((s) => {
          const img = s.image_base64 || s.image_url;
          return (
            <TouchableOpacity
              key={s.id}
              style={styles.sugChip}
              onPress={() => onAdd(s)}
              activeOpacity={0.85}
              testID={`suggestion-${s.id}`}
            >
              <View style={styles.sugThumb}>
                {img ? (
                  <Image source={{ uri: img }} style={styles.sugThumbPhoto} />
                ) : (
                  <Ionicons name="cafe-outline" size={18} color={C.ink3} />
                )}
              </View>
              <View style={{ minWidth: 0, flexShrink: 1 }}>
                <Text style={styles.sugName} numberOfLines={1}>
                  {s.name}
                </Text>
                <Money style={styles.sugPrice}>{THB(s.price)}</Money>
              </View>
              <Ionicons name="add" size={17} color={C.brand} />
            </TouchableOpacity>
          );
        })}
      </ScrollView>
    </View>
  );
}

// ---------- Cart Sidebar (shared between the tablet column + phone sheet) ----------
function CartSidebar({
  width,
  cart,
  customer,
  loyalty,
  crmDiscount,
  shopPromotionOn,
  subtotal,
  discountAmount,
  roundingAdj,
  total,
  cartCount,
  onClear,
  onRemoveCustomer,
  onPickCustomer,
  onPay,
  onPickFreeItem,
  onInc,
  onDec,
  onRemove,
  onEdit,
  embedded,
}: {
  /** Fixed column width on tablet; the phone sheet ignores it. */
  width?: number;
  cart: CartItem[];
  customer: Customer | null;
  loyalty: Loyalty;
  /** Baht the ticked CRM reward takes off the bill (0 for none or a free item). */
  crmDiscount: number;
  /** A shop promotion is on the bill, so a CRM reward cannot be ticked. */
  shopPromotionOn: boolean;
  subtotal: number;
  discountAmount: number;
  /** Whole-baht adjustment applied to the bill, kept off the discount. */
  roundingAdj: number;
  total: number;
  cartCount: number;
  onClear: () => void;
  onRemoveCustomer: () => void;
  /** Opens the customer picker. The cart is where a cashier is standing when
   *  they realise the bill needs a member on it, and on a phone-width layout
   *  — which is what a tablet held upright gets — it is the only place the
   *  control can be: there is no action bar under the grid to carry it. */
  onPickCustomer: () => void;
  onPay: () => void;
  /** Opens the product picker for a free-item CRM reward. */
  onPickFreeItem: () => void;
  onInc: (pid: string) => void;
  onDec: (pid: string) => void;
  onRemove: (pid: string) => void;
  onEdit: (item: CartItem) => void;
  embedded?: boolean;
}) {
  useT(); // re-render this screen when the language changes
  // Prices already include VAT (see the shop's tax setup), so the tax line is
  // the portion carved out of the total, not something added on top of it.
  const vat = total > 0 ? (total * 7) / 107 : 0;
  // Real tills are short. A Galaxy Tab A9 in landscape leaves this column
  // about 435pt, and the design's header, totals and Checkout button alone
  // want 318 of it — so on the full spacing there is nothing left for the
  // sale itself. Tighten the fixed furniture rather than let it win.
  const dense = useDense();
  // An inline row spends ~306pt on padding, the stepper, the line total and
  // the remove control. This column bottoms out at 320pt, which leaves the
  // product name 16pt — one letter and an ellipsis, which is what a cashier
  // was actually being shown. Under ~416pt the row stacks instead, exactly as
  // the phone sheet has always done.
  const stacked = embedded || (width ?? 0) < 416;

  return (
    <View
      style={[
        styles.cart,
        !!width && { width },
        embedded && styles.cartEmbedded,
      ]}
      testID="cart-sidebar"
    >
      {!embedded && (
        <View style={[styles.cartHead, dense && styles.cartHeadDense]}>
          <Text style={styles.cartTitle}>
            {tr("pos.cart")} <Text style={styles.cartCountText}>({cartCount})</Text>
          </Text>
          <View style={{ flex: 1 }} />
          {cart.length > 0 && (
            <TouchableOpacity
              style={styles.clearBtn}
              onPress={onClear}
              testID="clear-cart"
            >
              <Ionicons name="trash-outline" size={18} color={C.danger} />
              <Text style={styles.clearText}>{tr("pos.clear")}</Text>
            </TouchableOpacity>
          )}
        </View>
      )}

      <FlatList
        data={cart}
        keyExtractor={(i) => i.product_id}
        style={styles.cartList}
        contentContainerStyle={cart.length === 0 ? { flexGrow: 1 } : undefined}
        showsVerticalScrollIndicator={false}
        ItemSeparatorComponent={() => <View style={styles.crowSep} />}
        // The customer chip and the loyalty panel ride *inside* the list, not
        // above it. As siblings they were unscrollable blocks in a column of
        // fixed height, so a member holding five vouchers pushed the items,
        // the totals and the Checkout button off the bottom of a short tablet
        // and the sale could not be rung up at all. In the header they scroll
        // with the items, and the only things pinned are the two that have to
        // be reachable at every moment.
        ListHeaderComponent={
          customer ? (
            <>
              <View style={styles.custChip}>
                <View style={[styles.custDot, { backgroundColor: customer.color }]}>
                  <Text style={styles.custInitial}>
                    {customer.name?.[0]?.toUpperCase()}
                  </Text>
                </View>
                <Text style={styles.custName} numberOfLines={1}>
                  {customer.name}
                </Text>
                <TouchableOpacity onPress={onRemoveCustomer} testID="remove-customer" hitSlop={8}>
                  <Ionicons name="close" size={16} color={C.ink3} />
                </TouchableOpacity>
              </View>
              <LoyaltyPanel
                key={customer.id}
                loyalty={loyalty}
                orderTotal={subtotal}
                shopPromotionOn={shopPromotionOn}
                onPickFreeItem={onPickFreeItem}
                inScroller
              />
            </>
          ) : (
            // The only other way onto the customer picker is a tile under the
            // product grid, and a phone-width layout — a tablet held upright —
            // does not draw that bar at all. Without this there was no route
            // from the checkout to a customer on those screens.
            <TouchableOpacity
              style={styles.custAdd}
              onPress={onPickCustomer}
              testID="cart-add-customer"
            >
              <Ionicons name="person-add-outline" size={16} color={C.brand} />
              <Text style={styles.custAddText}>{tr("pos.add_customer")}</Text>
            </TouchableOpacity>
          )
        }
        ListEmptyComponent={
          <Empty
            icon="cart-outline"
            title={tr("pos.cart_is_empty")}
            note={tr("pos.tap_a_product_to_start_the")}
          />
        }
        // The ticked CRM reward, as a line of the order: its baht off, or the
        // free item the customer is taking. Nothing at a branch without CRM.
        ListFooterComponent={
          loyalty.reward && cart.length > 0 ? (
            <CrmRewardRow
              reward={loyalty.reward}
              discount={crmDiscount}
              freePick={loyalty.freePick}
              onPickFreeItem={onPickFreeItem}
              onRemove={() => loyalty.toggle(loyalty.reward!.id)}
            />
          ) : undefined
        }
        renderItem={({ item }) => (
          <View
            style={[styles.crow, stacked && styles.crowStacked]}
            testID={`cart-item-${item.product_id}`}
          >
            <TouchableOpacity
              style={styles.crowInfo}
              onPress={() => onEdit(item)}
              testID={`cart-item-edit-${item.product_id}`}
            >
              <Text style={styles.crowName} numberOfLines={2}>
                {item.name}
              </Text>
              {/* Add-ons: one short line each, priced per unit of the line. */}
              {(item.add_ons || []).map((a) => (
                <Text key={a.add_on_id} style={styles.crowAddOn} numberOfLines={1}
                      testID={`cart-item-addon-${a.add_on_id}`}>
                  {`+ ${a.qty > 1 ? `${a.qty}× ` : ""}${a.name}${a.price ? ` ${THB(a.price * a.qty)}` : ""}`}
                </Text>
              ))}
              {/* One secondary line, not two. A discount is the thing worth
                  saying; the unit price only earns the space when there is no
                  discount to report. */}
              {isFreeLine(item) ? (
                <Text style={styles.crowDisc}>{tr("pos.discount_free_not_billed")}</Text>
              ) : item.discount && item.discount > 0 ? (
                <Money style={styles.crowDisc}>
                  {`${THB(item.price)} · −${THB(item.discount)}`}
                </Money>
              ) : (
                <Money style={styles.crowUnit}>
                  {item.qty > 1 ? `${THB(item.price)} / ea` : THB(item.price)}
                </Money>
              )}
            </TouchableOpacity>

            <View style={stacked ? styles.crowControls : styles.crowControlsInline}>
            {/* A free line the till added by itself follows the lines that
                earn it: its quantity shows, but there is nothing to press. */}
            {item.auto ? (
            <View style={styles.qtyAuto} testID={`qty-auto-${item.product_id}`}>
              <Money style={[styles.qtyText, styles.qtyTextAuto]}>{item.qty}</Money>
            </View>
            ) : (
            <View style={styles.qty}>
              <TouchableOpacity
                style={styles.qtyBtn}
                onPress={() => onDec(item.product_id)}
                testID={`qty-dec-${item.product_id}`}
              >
                <Ionicons name="remove" size={17} color={C.ink2} />
              </TouchableOpacity>
              <Money style={styles.qtyText}>{item.qty}</Money>
              <TouchableOpacity
                style={styles.qtyBtn}
                onPress={() => onInc(item.product_id)}
                testID={`qty-inc-${item.product_id}`}
              >
                <Ionicons name="add" size={17} color={C.ink2} />
              </TouchableOpacity>
            </View>
            )}

            {stacked && <View style={{ flex: 1 }} />}

            <Money style={[styles.crowLine, stacked && { width: "auto" }]}>
              {isFreeLine(item)
                ? tr("pos.discount_free")
                : THB(lineGross(item) - (item.discount || 0))}
            </Money>

            {item.auto ? (
              // Holds the remove button's column so the totals stay aligned.
              <View style={styles.crowRm} />
            ) : (
            <TouchableOpacity
              onPress={() => onRemove(item.product_id)}
              style={styles.crowRm}
              testID={`remove-${item.product_id}`}
              hitSlop={6}
            >
              <Ionicons name="close" size={17} color={C.ink3} />
            </TouchableOpacity>
            )}
            </View>
          </View>
        )}
      />

      <View style={[styles.totals, dense && styles.totalsDense]}>
        <View style={[styles.tr, dense && styles.trDense]}>
          <Text style={styles.trLabel}>{tr("common.subtotal")}</Text>
          <Money style={styles.trValue}>{THB(subtotal)}</Money>
        </View>
        {discountAmount > 0 && (
          <View style={[styles.tr, dense && styles.trDense]}>
            <Text style={styles.trLabel}>{tr("common.discount")}</Text>
            <Money style={[styles.trValue, { color: C.ok }]}>
              {`−${THB(discountAmount)}`}
            </Money>
          </View>
        )}
        <View style={[styles.tr, dense && styles.trDense]}>
          <Text style={styles.trLabel}>{tr("pos.vat_7_pct_included")}</Text>
          <Money style={styles.trValue}>{THB(vat)}</Money>
        </View>
        {Math.abs(roundingAdj) > 0.001 && (
          <View style={[styles.tr, dense && styles.trDense]}>
            <Text style={styles.trLabel}>{tr("pos.rounding")}</Text>
            <Money style={styles.trValue}>
              {`${roundingAdj > 0 ? "+" : "−"}${THB(Math.abs(roundingAdj))}`}
            </Money>
          </View>
        )}
        <View style={styles.dash} />
        <View style={styles.trBig}>
          <Text style={styles.trBigLabel}>{tr("common.total")}</Text>
          <Money style={styles.trBigValue} numberOfLines={1}>
            <Text testID="cart-total">{THB(total)}</Text>
          </Money>
        </View>
      </View>

      <TouchableOpacity
        style={[
          styles.checkout,
          dense && styles.checkoutDense,
          cart.length === 0 && styles.checkoutOff,
        ]}
        disabled={cart.length === 0}
        onPress={onPay}
        activeOpacity={0.85}
        testID="pay-btn"
      >
        <Ionicons name="lock-closed-outline" size={20} color={C.surface} />
        <Text style={styles.checkoutText}>{tr("pos.checkout")}</Text>
        <View style={{ flex: 1 }} />
        <Money style={styles.checkoutAmt}>{THB(total)}</Money>
      </TouchableOpacity>
    </View>
  );
}


// ---------- Payment Method Constants ----------
const PAYMENT_METHODS = {
  CASH: "Cash",
  BEAM: "Beam",
  CARD_LINK: "Credit Card",
  BEAM_CARD: "Beam Card",
  EASY_PAY: "Easy Pay",
  CREDIT: "Credit",
  PROMPTPAY: "PromptPay",
  QR_KBANK: "QR Kbank",
  EDC: "EDC",
  CUSTOM: "Custom",
} as const;

// ---------- Payment Modal ----------
function PaymentModal({
  visible,
  total,
  itemsCount,
  cartCount,
  basket,
  onClose,
  onPay,
}: {
  visible: boolean;
  total: number;
  itemsCount: number;
  cartCount: number;
  // What is being rung up, sent with a Beam QR so the server's record of it
  // (TillBeamCharge.items) can say what an unpaid QR was for.
  basket: { product: string; quantity: number }[];
  onClose: () => void;
  onPay: (
    method: string,
    paid: number,
    meta?: {
      beamChargeId?: string;
      beamLinkId?: string;
      omiseLinkId?: string;
      omiseChargeId?: string;
    },
  ) => void;
}) {
  useT(); // re-render this screen when the language changes
  const [amount, setAmount] = useState("");
  const [method, setMethod] = useState("Cash");
  // The keypad is opt-in. Quick-tender chips cover almost every cash sale, so
  // showing twelve keys by default puts arithmetic in front of a task that
  // rarely needs it.
  const [showPad, setShowPad] = useState(false);

  useEffect(() => {
    if (visible) {
      setAmount("");
      setMethod("Cash");
      setShowPad(false);
    }
  }, [visible]);

  // Cash, Beam QR, the Beam card link and Custom Pay are exposed.  The rest
  // are still implemented (Omise card link, EasyPay, Credit, PromptPay,
  // QR Kbank, EDC) — we just hide their tiles from the payment modal.
  // Re-enable by un-commenting any of the lines below.
  //
  // Card goes through Beam only: running two card rails side by side made the
  // cashier choose between two tiles that look identical to the guest, and the
  // surcharges differ.  Omise stays wired for orders already taken on it.
  //
  // Custom Pay is the catch-all for money taken outside the till's own rails
  // (a bank EDC terminal, a co-pay scheme): the cashier records which provider
  // settled the bill and the amount is marked paid in full.  Nothing is
  // charged from here, so it must stay a deliberate pick — `isCustomReady`
  // keeps Confirm disabled until a provider is chosen.
  const methods = [
    { key: PAYMENT_METHODS.CASH, icon: "cash-outline" as const },
    { key: PAYMENT_METHODS.BEAM, icon: "scan-outline" as const },
    { key: PAYMENT_METHODS.BEAM_CARD, icon: "card-outline" as const },
    { key: PAYMENT_METHODS.CUSTOM, icon: "wallet-outline" as const },
    // { key: PAYMENT_METHODS.CARD_LINK, icon: "card-outline" as const },
    // { key: PAYMENT_METHODS.EASY_PAY, icon: "qr-code-outline" as const },
    // { key: PAYMENT_METHODS.CREDIT, icon: "card-outline" as const },
    // { key: PAYMENT_METHODS.PROMPTPAY, icon: "phone-portrait-outline" as const },
    // { key: PAYMENT_METHODS.QR_KBANK, icon: "qr-code" as const },
    // { key: PAYMENT_METHODS.EDC, icon: "print-outline" as const },
  ];

  // Custom Pay's list comes from the backoffice, read each time Checkout opens
  // so a change there reaches the next sale.  `null` until the first answer; a
  // failed read keeps the list already on screen.
  const [customOptions, setCustomOptions] = useState<string[] | null>(null);
  useEffect(() => {
    if (!visible) return;
    let alive = true;
    (async () => {
      let names: string[] | null = null;
      try {
        const res = await apiFetch(`${API}/payment-types`);
        if (res.ok) names = customTypeNames(await safeJson<any>(res, null));
      } catch {}
      if (alive) setCustomOptions((cur) => names ?? cur ?? FALLBACK_CUSTOM_TYPES);
    })();
    return () => { alive = false; };
  }, [visible]);
  const [customPick, setCustomPick] = useState("");
  const [orderRef, setOrderRef] = useState("");
  const [cardLast4, setCardLast4] = useState("");
  const [cardType, setCardType] = useState("");
  const [bankPick, setBankPick] = useState("");
  // Beam QR state
  const [beamChargeId, setBeamChargeId] = useState<string | null>(null);
  const [beamQrImage, setBeamQrImage] = useState<string | null>(null);
  const [beamStatus, setBeamStatus] = useState<"idle" | "loading" | "pending" | "completed" | "failed">("idle");
  const [beamError, setBeamError] = useState<string | null>(null);
  // True while Cancel / close asks Beam one last time before dropping the QR.
  const [beamLeaving, setBeamLeaving] = useState(false);

  // Omise credit-card payment-link state (mirrors the Beam flow: generate a
  // hosted-checkout link, render its URL as a QR, poll until the card charge
  // succeeds).  ``omiseFinal`` is the grand total the customer is charged
  // (goods + processing fee + fee VAT) so the success screen is accurate.
  const [omiseLinkId, setOmiseLinkId] = useState<string | null>(null);
  const [omiseQrImage, setOmiseQrImage] = useState<string | null>(null);
  const [omiseStatus, setOmiseStatus] = useState<"idle" | "loading" | "pending" | "completed" | "failed">("idle");
  const [omiseError, setOmiseError] = useState<string | null>(null);
  const [omiseBreakdown, setOmiseBreakdown] = useState<{
    goods: number; vat: number; fee: number; feeVat: number; total: number;
  } | null>(null);

  // Beam credit-card payment-link state (same flow as Omise, but via Beam's
  // payment-link API and the Beam card surcharge).
  const [beamCardLinkId, setBeamCardLinkId] = useState<string | null>(null);
  const [beamCardQrImage, setBeamCardQrImage] = useState<string | null>(null);
  const [beamCardStatus, setBeamCardStatus] = useState<"idle" | "loading" | "pending" | "completed" | "failed">("idle");
  const [beamCardError, setBeamCardError] = useState<string | null>(null);
  const [beamCardBreakdown, setBeamCardBreakdown] = useState<{
    goods: number; vat: number; fee: number; feeVat: number; total: number;
  } | null>(null);

  // Reset Beam state to idle (used by modal-open cleanup, Cancel, and Retry).
  const resetBeam = useCallback(() => {
    setBeamStatus("idle");
    setBeamChargeId(null);
    setBeamQrImage(null);
    setBeamError(null);
  }, []);

  const resetOmise = useCallback(() => {
    setOmiseStatus("idle");
    setOmiseLinkId(null);
    setOmiseQrImage(null);
    setOmiseError(null);
    setOmiseBreakdown(null);
  }, []);

  const resetBeamCard = useCallback(() => {
    setBeamCardStatus("idle");
    setBeamCardLinkId(null);
    setBeamCardQrImage(null);
    setBeamCardError(null);
    setBeamCardBreakdown(null);
  }, []);

  useEffect(() => {
    if (visible) {
      setCustomPick(""); setOrderRef("");
      setCardLast4(""); setCardType(""); setBankPick("");
      resetBeam();
      resetOmise();
      resetBeamCard();
    }
  }, [visible, resetBeam, resetOmise, resetBeamCard]);

  const paid = amount ? parseFloat(amount) : total;
  const canPay = paid >= total;

  const { width: winW } = useWindowDimensions();
  const isNarrow = winW < 720;
  // A 713px-tall tablet was clipping "Change to give" behind the footer, so a
  // plain cash sale needed a scroll to read its own answer.
  const dense = useDense();

  const onKey = (k: string) => {
    if (k === "clear") setAmount("");
    else if (k === "back") setAmount((a) => a.slice(0, -1));
    else if (k === ".") {
      if (!amount.includes(".")) setAmount((a) => (a || "0") + ".");
    } else setAmount((a) => (a === "0" ? k : a + k));
  };


  // Quick-tender chips — what a guest actually hands over: the next round
  // twenty, the next hundred, then the notes above that. A normal cash sale
  // becomes two taps and no arithmetic.
  const tenders = useMemo(() => {
    const out: number[] = [];
    for (const step of [20, 100, 500, 1000]) {
      const v = Math.ceil(total / step) * step;
      if (v > 0 && !out.includes(v)) out.push(v);
    }
    return out.sort((a, b) => a - b).slice(0, 4);
  }, [total]);

  const change = Math.max(0, paid - total);

  // Create a Beam QR charge and start polling for completion.
  // `referenceId` is a temporary client-side ref (e.g. POS-<timestamp>) — the real order
  // is created in handlePaySuccess after the polling effect confirms COMPLETED.
  const startBeamCharge = async (referenceId: string) => {
    setBeamStatus("loading");
    setBeamError(null);
    try {
      const res = await apiFetch(`${API}/beam/charge`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount: total, reference_id: referenceId, description: `Order ${referenceId}`, items: basket }),
      });
      const data = await res.json();
      if (!res.ok) {
        setBeamStatus("failed");
        setBeamError(data.detail || tr("pos.failed_to_create_beam_charge"));
        return;
      }
      setBeamChargeId(data.charge_id);
      setBeamQrImage(data.qr_image || null);
      setBeamStatus(data.status === "SUCCEEDED" || data.status === "COMPLETED" ? "completed" : "pending");
    } catch {
      setBeamStatus("failed");
      setBeamError(tr("pos.cannot_reach_payment_server"));
    }
  };

  // Capture the latest onPay / total in refs so the polling effect's deps stay stable
  // and the interval doesn't get torn down on every parent re-render.
  const onPayRef = useRef(onPay);
  const totalRef = useRef(total);
  useEffect(() => { onPayRef.current = onPay; }, [onPay]);
  useEffect(() => { totalRef.current = total; }, [total]);

  // The charge whose sale has been handed to onPay. Both the poll and the
  // last check on Cancel / close (leaveBeamQr) can see "paid" for the same
  // charge; only the first may save the sale.
  const beamPaidRef = useRef<string | null>(null);
  const settleBeamPaid = (chargeId: string) => {
    if (beamPaidRef.current === chargeId) return;
    beamPaidRef.current = chargeId;
    setBeamStatus("completed");
    onPayRef.current("Beam QR", totalRef.current, { beamChargeId: chargeId });
  };

  // Poll Beam charge status until completed/failed
  useEffect(() => {
    if (beamStatus !== "pending" || !beamChargeId) return;
    // Only the first "paid" answer acts. A check starts every few seconds
    // whether or not the last one has answered, so a tablet off wifi queues a
    // pile of them; back online they all said "paid" together and each saved
    // the sale (PS000010938/39: two bills, one Beam charge). clearInterval
    // stops new checks, not the ones already waiting, so each answer has to
    // look at `settled` after its await. Same for the two card polls below.
    let settled = false;
    const interval = setInterval(async () => {
      if (settled) return;
      try {
        const res = await apiFetch(`${API}/beam/charge/${beamChargeId}`);
        if (!res.ok) return;
        const data = await res.json();
        if (settled) return;
        // Beam reports a paid charge as "SUCCEEDED" (the charge.succeeded webhook /
        // GET /charges/{id} status). Accept "COMPLETED" too for forward-compat.
        if (data.status === "SUCCEEDED" || data.status === "COMPLETED") {
          settled = true;
          clearInterval(interval);
          settleBeamPaid(beamChargeId);
        } else if (data.status === "FAILED" || data.status === "EXPIRED") {
          settled = true;
          setBeamStatus("failed");
          setBeamError(tr("pos.payment_status_try_again", { status: data.status.toLowerCase() }));
          clearInterval(interval);
        }
      } catch { /* ignore transient errors */ }
    }, BEAM_POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [beamStatus, beamChargeId]);

  // Cancel, Back and the close button all drop a QR that is still waiting.
  // The till only saves the sale when a poll sees "paid", so dropping it a
  // moment before the money lands loses the sale (PS000011903: paid 0.8 s
  // after the last poll, then rung up again as Custom). Ask Beam once more
  // first; if it is still unpaid, make the cashier say so.
  const leaveBeamQr = async (then: () => void) => {
    const chargeId = beamChargeId;
    if (beamStatus !== "pending" || !chargeId) {
      then();
      return;
    }
    if (beamLeaving) return;
    setBeamLeaving(true);
    let status = "";
    try {
      const res = await apiFetch(`${API}/beam/charge/${chargeId}`);
      if (res.ok) status = (await res.json()).status || "";
    } catch { /* unknown: treated as still waiting */ }
    setBeamLeaving(false);
    if (status === "SUCCEEDED" || status === "COMPLETED") {
      settleBeamPaid(chargeId);
      return;
    }
    if (beamPaidRef.current === chargeId) return; // the poll got there first
    if (status === "FAILED" || status === "EXPIRED") {
      resetBeam();
      then();
      return;
    }
    showAlert(tr("pos.beam_leave_title"), tr("pos.beam_leave_message"), [
      { text: tr("pos.beam_keep_waiting"), style: "cancel" },
      {
        text: tr("pos.beam_cancel_anyway"),
        style: "destructive",
        onPress: () => {
          if (beamPaidRef.current === chargeId) return; // paid while asking
          resetBeam();
          then();
        },
      },
    ]);
  };
  const closePayment = () => leaveBeamQr(onClose);

  // Leaving the app must not sign the till out while a QR is being made or
  // waits to be paid: the sign-out closes this screen, and with it the only
  // poll that saves the sale (lib/appLock). Card links count too: the
  // customer pays those on their own phone just the same.
  const qrWaiting = [beamStatus, beamCardStatus, omiseStatus].some(
    (s) => s === "loading" || s === "pending",
  );
  useEffect(() => {
    holdLock("payment-qr", visible && qrWaiting);
  }, [visible, qrWaiting]);
  useEffect(() => () => holdLock("payment-qr", false), []);

  // Create an Omise payment Link for a credit-card charge.  The backend adds
  // the 3.65% processing fee + 7% VAT on that fee on top of the goods total
  // and returns the hosted-checkout URL we render as a QR.
  const startOmiseLink = async (referenceId: string) => {
    setOmiseStatus("loading");
    setOmiseError(null);
    try {
      const res = await apiFetch(`${API}/omise/link`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount: total, title: `Order ${referenceId}`, description: `Order ${referenceId}` }),
      });
      const data = await res.json();
      if (!res.ok) {
        setOmiseStatus("failed");
        setOmiseError(data.detail || tr("pos.failed_to_create_payment_link"));
        return;
      }
      setOmiseLinkId(data.link_id);
      setOmiseQrImage(makeQrDataUrl(data.payment_uri));
      setOmiseBreakdown({
        goods: Number(data.goods_total) || total,
        vat: Number(data.vat_amount) || 0,
        fee: Number(data.processing_fee) || 0,
        feeVat: Number(data.processing_fee_vat) || 0,
        total: Number(data.amount_total) || total,
      });
      setOmiseStatus("pending");
    } catch {
      setOmiseStatus("failed");
      setOmiseError(tr("pos.cannot_reach_payment_server"));
    }
  };

  // Poll the Omise link until a card charge succeeds (or fails).  On success
  // the grand total (goods + fee + fee VAT) is what was charged.
  const omiseBreakdownRef = useRef(omiseBreakdown);
  useEffect(() => { omiseBreakdownRef.current = omiseBreakdown; }, [omiseBreakdown]);
  useEffect(() => {
    if (omiseStatus !== "pending" || !omiseLinkId) return;
    let settled = false;
    const interval = setInterval(async () => {
      if (settled) return;
      try {
        const res = await apiFetch(`${API}/omise/link/${omiseLinkId}`);
        if (!res.ok) return;
        const data = await res.json();
        if (settled) return;
        if (data.status === "successful") {
          settled = true;
          setOmiseStatus("completed");
          clearInterval(interval);
          const charged = omiseBreakdownRef.current?.total ?? totalRef.current;
          onPayRef.current(PAYMENT_METHODS.CARD_LINK, charged, {
            omiseLinkId,
            omiseChargeId: data.charge_id,
          });
        } else if (data.status === "failed") {
          settled = true;
          setOmiseStatus("failed");
          setOmiseError(tr("pos.card_payment_failed_try_again"));
          clearInterval(interval);
        }
      } catch { /* ignore transient errors */ }
    }, OMISE_POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [omiseStatus, omiseLinkId]);

  // Create a Beam card payment Link.  Same shape as the Omise flow: the backend
  // adds the Beam card fee + 7% VAT on top of the goods total and returns a
  // hosted-checkout URL we render as a QR.
  const startBeamCardLink = async (referenceId: string) => {
    setBeamCardStatus("loading");
    setBeamCardError(null);
    try {
      const res = await apiFetch(`${API}/beam/payment-link`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ amount: total, reference_id: referenceId, description: `Order ${referenceId}` }),
      });
      const data = await res.json();
      if (!res.ok) {
        setBeamCardStatus("failed");
        setBeamCardError(data.detail || tr("pos.failed_to_create_payment_link"));
        return;
      }
      setBeamCardLinkId(data.link_id);
      setBeamCardQrImage(makeQrDataUrl(data.payment_uri));
      setBeamCardBreakdown({
        goods: Number(data.goods_total) || total,
        vat: Number(data.vat_amount) || 0,
        fee: Number(data.processing_fee) || 0,
        feeVat: Number(data.processing_fee_vat) || 0,
        total: Number(data.amount_total) || total,
      });
      setBeamCardStatus("pending");
    } catch {
      setBeamCardStatus("failed");
      setBeamCardError(tr("pos.cannot_reach_payment_server"));
    }
  };

  // Poll the Beam payment link until the card charge succeeds (or fails).
  const beamCardBreakdownRef = useRef(beamCardBreakdown);
  useEffect(() => { beamCardBreakdownRef.current = beamCardBreakdown; }, [beamCardBreakdown]);
  useEffect(() => {
    if (beamCardStatus !== "pending" || !beamCardLinkId) return;
    let settled = false;
    const interval = setInterval(async () => {
      if (settled) return;
      try {
        const res = await apiFetch(`${API}/beam/payment-link/${beamCardLinkId}`);
        if (!res.ok) return;
        const data = await res.json();
        if (settled) return;
        if (data.status === "successful") {
          settled = true;
          setBeamCardStatus("completed");
          clearInterval(interval);
          const charged = beamCardBreakdownRef.current?.total ?? totalRef.current;
          onPayRef.current(PAYMENT_METHODS.BEAM_CARD, charged, {
            beamLinkId: beamCardLinkId,
            beamChargeId: data.charge_id,
          });
        } else if (data.status === "failed") {
          settled = true;
          setBeamCardStatus("failed");
          setBeamCardError(tr("pos.card_payment_failed_try_again"));
          clearInterval(interval);
        }
      } catch { /* ignore transient errors */ }
    }, BEAM_POLL_INTERVAL_MS);
    return () => clearInterval(interval);
  }, [beamCardStatus, beamCardLinkId]);

  // Derived flags for the right-panel tr("pos.payment_confirm") button — extracted so
  // the JSX below stays readable.
  const isQrLikeMethod = method === PAYMENT_METHODS.QR_KBANK || method === PAYMENT_METHODS.PROMPTPAY || method === PAYMENT_METHODS.BEAM;
  const isCustomReady =
    method === PAYMENT_METHODS.CUSTOM && !!customOptions?.includes(customPick);
  const isCreditReady = method === PAYMENT_METHODS.CREDIT && !!(cardType || bankPick);
  const isBeamBusy =
    method === PAYMENT_METHODS.BEAM &&
    (beamStatus === "loading" || beamStatus === "pending" || beamStatus === "completed");
  const isOmiseBusy =
    method === PAYMENT_METHODS.CARD_LINK &&
    (omiseStatus === "loading" || omiseStatus === "pending" || omiseStatus === "completed");
  const isBeamCardBusy =
    method === PAYMENT_METHODS.BEAM_CARD &&
    (beamCardStatus === "loading" || beamCardStatus === "pending" || beamCardStatus === "completed");
  const isCardLink = method === PAYMENT_METHODS.CARD_LINK;
  const isBeamCard = method === PAYMENT_METHODS.BEAM_CARD;
  // A Beam QR left waiting under another method keeps polling, and would save
  // a second sale if the customer then paid it. Cancel the QR first.
  const beamQrWaiting = beamStatus === "loading" || beamStatus === "pending";
  const canConfirm =
    (isQrLikeMethod || isCustomReady || isCreditReady || isCardLink || isBeamCard || canPay) &&
    !isBeamBusy && !isOmiseBusy && !isBeamCardBusy && !beamQrWaiting;

  const confirmLabel = (() => {
    if (method === PAYMENT_METHODS.BEAM) {
      if (beamStatus === "loading") return tr("pos.generating");
      if (beamStatus === "pending") return tr("pos.waiting_for_scan");
      return tr("pos.generate_qr");
    }
    if (method === PAYMENT_METHODS.CARD_LINK) {
      if (omiseStatus === "loading") return tr("pos.generating");
      if (omiseStatus === "pending") return tr("pos.waiting_for_payment");
      return tr("pos.generate_card_qr");
    }
    if (method === PAYMENT_METHODS.BEAM_CARD) {
      if (beamCardStatus === "loading") return tr("pos.generating");
      if (beamCardStatus === "pending") return tr("pos.waiting_for_payment");
      return tr("pos.generate_card_qr");
    }
    return tr("pos.payment_confirm");
  })();

  const handleConfirmPayment = () => {
    if (!canConfirm) return;
    if (method === PAYMENT_METHODS.BEAM) {
      // Generate QR — use a temp reference ID; actual order is created when polling confirms
      const ref = `POS-${Date.now()}`;
      startBeamCharge(ref);
      return;
    }
    if (method === PAYMENT_METHODS.CARD_LINK) {
      // Create the Omise hosted-checkout link; the order is created when the
      // polling effect confirms the card charge succeeded.
      const ref = `POS-${Date.now()}`;
      startOmiseLink(ref);
      return;
    }
    if (method === PAYMENT_METHODS.BEAM_CARD) {
      // Create the Beam card payment link; the order is created when the
      // polling effect confirms the card charge succeeded.
      const ref = `POS-${Date.now()}`;
      startBeamCardLink(ref);
      return;
    }
    const finalMethod =
      method === PAYMENT_METHODS.CUSTOM && customPick
        ? `${PAYMENT_METHODS.CUSTOM} · ${customPick}`
        : method === PAYMENT_METHODS.CREDIT && (cardType || bankPick)
          ? `${PAYMENT_METHODS.CREDIT} · ${cardType || bankPick}${cardLast4 ? ` ····${cardLast4}` : ""}`
          : method;
    const finalPaid =
      method === PAYMENT_METHODS.QR_KBANK ||
      method === PAYMENT_METHODS.PROMPTPAY ||
      method === PAYMENT_METHODS.CUSTOM ||
      method === PAYMENT_METHODS.CREDIT
        ? total
        : paid;
    onPay(finalMethod, finalPaid);
  };

  // Icon tint per method — cash green, QR blue, card purple. The tints are
  // the same ones the Orders list uses for a paid row, so "how was this paid"
  // reads the same colour on both screens.
  const methodTint: Record<string, { bg: string; fg: string }> = {
    [PAYMENT_METHODS.CASH]: { bg: C.okTint, fg: C.okDark },
    [PAYMENT_METHODS.BEAM]: { bg: C.brandTintSoft, fg: C.brand },
    [PAYMENT_METHODS.PROMPTPAY]: { bg: C.brandTintSoft, fg: C.brand },
    [PAYMENT_METHODS.QR_KBANK]: { bg: C.brandTintSoft, fg: C.brand },
    [PAYMENT_METHODS.CARD_LINK]: { bg: C.accentTint, fg: C.accentDark },
    [PAYMENT_METHODS.BEAM_CARD]: { bg: C.accentTint, fg: C.accentDark },
    // Custom Pay settles off the till, so it gets no rail colour — grey on
    // purpose, not a fall-through.
    [PAYMENT_METHODS.CUSTOM]: { bg: C.neutralTint, fg: C.ink2Soft },
  };

  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={closePayment}>
      <View style={[styles.overlay, isNarrow && { padding: 0 }]}>
        <View
          style={[styles.payModal, isNarrow && styles.payModalNarrow]}
          testID="payment-modal"
        >
          {/* ── Header ── */}
          <View style={[styles.payHead, dense && { height: 60 }]}>
            <Text style={styles.payHeadTitle}>{tr("pos.checkout")}</Text>
            {!isNarrow && (
              // Tag defaults to flex-start so it never stretches in a column;
              // in this centred row it has to opt back in.
              <Tag tone="info" mono style={{ alignSelf: "center" }}>
                {tr("pos.items_pcs", { count: itemsCount, pcs: cartCount })}
              </Tag>
            )}
            <View style={{ flex: 1 }} />
            <TouchableOpacity
              style={styles.xbtn}
              onPress={closePayment}
              testID="close-payment"
            >
              <Ionicons name="close" size={18} color={C.ink2Soft} />
            </TouchableOpacity>
          </View>

          <View style={[styles.paySplit, isNarrow && { flexDirection: "column" }]}>
            {/* ── Method column ── */}
            <ScrollView
              style={isNarrow ? styles.payLeftNarrow : styles.payLeftWrap}
              contentContainerStyle={
                isNarrow ? styles.payLeftNarrowInner : styles.payLeft
              }
              horizontal={isNarrow}
              showsHorizontalScrollIndicator={false}
              showsVerticalScrollIndicator={false}
            >
              {methods.map((m) => {
                const on = method === m.key;
                const tint = methodTint[m.key] || { bg: C.neutralTint, fg: C.ink2Soft };
                return (
                  <TouchableOpacity
                    key={m.key}
                    style={[
                      styles.pm,
                      on && styles.pmOn,
                      isNarrow && styles.pmNarrow,
                    ]}
                    onPress={() => setMethod(m.key)}
                    activeOpacity={0.8}
                    testID={`pay-method-${m.key}`}
                  >
                    <View style={[styles.pmIcon, { backgroundColor: tint.bg }]}>
                      <Ionicons name={m.icon} size={20} color={tint.fg} />
                    </View>
                    <Text
                      style={[styles.pmText, on && styles.pmTextOn]}
                      numberOfLines={1}
                    >
                      {methodLabel(m.key)}
                    </Text>
                  </TouchableOpacity>
                );
              })}

              {/* Split-bill note removed — it explained a flow the till
                  does not actually offer yet. */}
            </ScrollView>

            {/* ── Detail column ── */}
            <View style={styles.payRight}>
              <View style={[styles.due, dense && { paddingTop: 14, paddingBottom: 12 }]}>
                <Text style={styles.dueLabel}>{tr("pos.amount_due")}</Text>
                <Money style={[styles.dueVal, dense && { fontSize: 30 }]} numberOfLines={1}>
                  {THB(total)}
                </Money>
              </View>

              {method !== PAYMENT_METHODS.CASH && (
              <ScrollView
                style={{ flex: 1 }}
                contentContainerStyle={[styles.payPane, dense && { padding: 18, paddingTop: 14 }]}
                showsVerticalScrollIndicator={false}
              >
            {method === PAYMENT_METHODS.EASY_PAY ? (
              <View style={styles.easyPayPane} testID="easypay-pane">
                <Text style={styles.easyPayThai}>{tr("pos.payeasy_tagline")}</Text>
                <Text style={styles.easyPayTitle}>{tr("pos.pay_easy")}</Text>
                <View style={styles.easyPayBadges}>
                  {["รองรับบัตรเครดิต/เดบิต", "QR Payment ทุกธนาคาร", "e-Wallet ทุกค่าย"].map((b) => (
                    <View key={b} style={styles.easyPayBadge}><Text style={styles.easyPayBadgeText}>{b}</Text></View>
                  ))}
                </View>
                <View style={styles.easyPayCard}>
                  <View style={styles.easyPayDevicePlaceholder}>
                    <Ionicons name="tablet-landscape" size={80} color={C.brand} />
                    <Ionicons name="qr-code" size={32} color={C.ink} style={{ position: "absolute", bottom: 4, right: 4 }} />
                  </View>
                  <View style={styles.easyPayBrandGrid}>
                    {[
                      { name: "VISA", color: "#1A1F71" },
                      { name: "MC", color: "#EB001B" },
                      { name: "UP", color: "#E21836" },
                      { name: "JCB", color: "#0E4C96" },
                      { name: "LINE", color: "#06C755" },
                      { name: "True", color: C.danger },
                      { name: "Ali", color: "#1677FF" },
                      { name: "PP", color: "#00457C" },
                      { name: tr("common.shop"), color: "#EE4D2D" },
                      { name: "KB", color: "#138F2D" },
                      { name: "SCB", color: "#4E2D80" },
                      { name: "Laz", color: "#0F146D" },
                    ].map((b) => (
                      <View key={b.name} style={[styles.easyPayBrandPill, { backgroundColor: b.color }]}>
                        <Text style={styles.easyPayBrandText}>{b.name}</Text>
                      </View>
                    ))}
                  </View>
                </View>
                <TouchableOpacity style={styles.easyPayRegister}>
                  <Text style={styles.easyPayRegisterText}>{tr("pos.apply_for_service")}</Text>
                </TouchableOpacity>
              </View>
            ) : method === PAYMENT_METHODS.PROMPTPAY ? (
              <View style={styles.promptPayPane} testID="promptpay-pane">
                <View style={styles.thaiQrHeader}>
                  <Ionicons name="grid" size={28} color={C.surface} />
                  <Text style={styles.thaiQrTitle}>{tr("pos.thai_qr")}{"\n"}{tr("pos.payment")}</Text>
                </View>
                <View style={styles.promptPayLogoBox}>
                  <View style={styles.promptPayLogoPill}>
                    <Text style={styles.promptPayLogoText}>{tr("pos.promptpay")}</Text>
                  </View>
                </View>
                <Text style={styles.promptPayInvalid}>{tr("pos.invalid_promptpay_id")}</Text>
                <Text style={styles.promptPayHint}>
                  {tr("pos.please_enter_mobile_no_citizen_id")}{"\n"}{tr("pos.setting")}{">"} {tr("common.payment")}
                </Text>
                <TouchableOpacity style={styles.printQrBtn}>
                  <Ionicons name="print-outline" size={16} color={C.ink2} />
                  <Text style={styles.printQrText}>{tr("pos.print_qr_code")}</Text>
                </TouchableOpacity>
              </View>
            ) : method === PAYMENT_METHODS.QR_KBANK ? (
              <View style={styles.qrKbankPane} testID="qrkbank-pane">
                <View style={styles.thaiQrHeader}>
                  <Ionicons name="grid" size={28} color={C.surface} />
                  <Text style={styles.thaiQrTitle}>{tr("pos.thai_qr")}{"\n"}{tr("pos.payment")}</Text>
                </View>
                <View style={styles.kbankBrandRow}>
                  {[
                    { t: "PromptPay", bg: "#00457C" },
                    { t: "VISA", bg: "#1A1F71" },
                    { t: "Mastercard", bg: "#EB001B" },
                    { t: "UnionPay", bg: "#E21836" },
                  ].map((p) => (
                    <View key={p.t} style={[styles.kbankBrandPill, { backgroundColor: p.bg }]}>
                      <Text style={styles.kbankBrandText}>{p.t}</Text>
                    </View>
                  ))}
                </View>
                <Text style={styles.kbankSupportText}>
                  {tr("pos.support_payment_type_thai_qr_promptpay")}
                </Text>
                <View style={styles.kbankByRow}>
                  <Text style={styles.kbankByLabel}>{tr("pos.by")}</Text>
                  <View style={[styles.kbankLogoPill, { backgroundColor: "#138F2D" }]}>
                    <Text style={styles.kbankLogoText}>{tr("pos.kbank")}</Text>
                  </View>
                </View>
                <View style={styles.kbankIllustration}>
                  <Ionicons name="phone-portrait-outline" size={56} color={C.ink2} />
                  <Ionicons name="qr-code" size={32} color={C.ink} style={{ position: "absolute", bottom: 0, right: 0 }} />
                </View>
                <TouchableOpacity style={styles.kbankRegisterBtn}>
                  <Text style={styles.kbankRegisterText}>{tr("pos.register")}</Text>
                </TouchableOpacity>
              </View>
            ) : method === PAYMENT_METHODS.BEAM ? (
              <View style={styles.beamPane} testID="beam-pane">
                {/* Header */}
                <View style={styles.beamHeader}>
                  <View style={styles.beamLogoBox}>
                    <Ionicons name="scan-outline" size={28} color={C.brand} />
                  </View>
                  <View style={{ flex: 1 }}>
                    <Text style={styles.beamTitle}>{tr("pos.promptpay_qr")}</Text>
                    <Text style={styles.beamSub}>{tr("pos.scan_with_any_thai_banking_app")}</Text>
                  </View>
                </View>

                {beamStatus === "idle" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="qr-code-outline" size={72} color={C.lineStrong} />
                    <Text style={styles.beamIdleText}>{tr("pos.tap_generate_qr_hint")}</Text>
                  </View>
                )}

                {beamStatus === "loading" && (
                  <View style={styles.beamIdleBox}>
                    <ActivityIndicator size="large" color={C.brand} />
                    <Text style={styles.beamIdleText}>{tr("pos.generating_qr_code")}</Text>
                  </View>
                )}

                {(beamStatus === "pending") && beamQrImage && (
                  <View style={styles.beamQrBox}>
                    <Image
                      source={{ uri: beamQrImage.startsWith("data:") ? beamQrImage : `data:image/png;base64,${beamQrImage}` }}
                      style={styles.beamQrImage}
                      resizeMode="contain"
                    />
                    <View style={styles.beamWaiting}>
                      <ActivityIndicator size="small" color={C.brand} />
                      <Text style={styles.beamWaitingText}>{tr("pos.waiting_for_customer_to_pay")}</Text>
                    </View>
                    <TouchableOpacity
                      style={styles.beamCancelBtn}
                      onPress={() => leaveBeamQr(() => {})}
                      disabled={beamLeaving}
                      testID="beam-cancel"
                    >
                      {beamLeaving
                        ? <ActivityIndicator size="small" color={C.brand} />
                        : <Text style={styles.beamCancelText}>{tr("pos.cancel")}</Text>}
                    </TouchableOpacity>
                  </View>
                )}

                {beamStatus === "failed" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="alert-circle-outline" size={48} color={C.danger} />
                    <Text style={[styles.beamIdleText, { color: C.danger }]}>{beamError || tr("pos.payment_failed")}</Text>
                    <TouchableOpacity
                      style={styles.beamRetryBtn}
                      onPress={resetBeam}
                    >
                      <Text style={styles.beamRetryText}>{tr("pos.try_again")}</Text>
                    </TouchableOpacity>
                  </View>
                )}

                <Text style={styles.beamAmount}>{THB(total)}</Text>
              </View>
            ) : method === PAYMENT_METHODS.CARD_LINK ? (
              <View style={styles.beamPane} testID="cardlink-pane">
                {/* Header */}
                <View style={styles.beamHeader}>
                  <View style={styles.beamLogoBox}>
                    <Ionicons name="card-outline" size={28} color={C.brand} />
                  </View>
                  <View style={{ flex: 1 }}>
                    <Text style={styles.beamTitle}>{tr("pos.card_omise")}</Text>
                    <Text style={styles.beamSub}>{tr("pos.visa_mastercard_jcb_scan_to_pay")}</Text>
                  </View>
                </View>

                {omiseStatus === "idle" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="qr-code-outline" size={72} color={C.lineStrong} />
                    <Text style={styles.beamIdleText}>
                      {tr("pos.tap_generate_card_qr_hint")}
                    </Text>
                  </View>
                )}

                {omiseStatus === "loading" && (
                  <View style={styles.beamIdleBox}>
                    <ActivityIndicator size="large" color={C.brand} />
                    <Text style={styles.beamIdleText}>{tr("pos.generating_payment_link")}</Text>
                  </View>
                )}

                {omiseStatus === "pending" && omiseQrImage && (
                  <View style={styles.beamQrBox}>
                    <Image
                      source={{ uri: omiseQrImage }}
                      style={styles.beamQrImage}
                      resizeMode="contain"
                    />
                    <View style={styles.beamWaiting}>
                      <ActivityIndicator size="small" color={C.brand} />
                      <Text style={styles.beamWaitingText}>{tr("pos.waiting_for_card_payment")}</Text>
                    </View>
                    <TouchableOpacity
                      style={styles.beamCancelBtn}
                      onPress={resetOmise}
                      testID="cardlink-cancel"
                    >
                      <Text style={styles.beamCancelText}>{tr("pos.cancel")}</Text>
                    </TouchableOpacity>
                  </View>
                )}

                {omiseStatus === "failed" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="alert-circle-outline" size={48} color={C.danger} />
                    <Text style={[styles.beamIdleText, { color: C.danger }]}>{omiseError || tr("pos.payment_failed")}</Text>
                    <TouchableOpacity style={styles.beamRetryBtn} onPress={resetOmise}>
                      <Text style={styles.beamRetryText}>{tr("pos.try_again")}</Text>
                    </TouchableOpacity>
                  </View>
                )}

                {/* Fee + VAT breakdown so the cashier can explain the surcharge */}
                {omiseBreakdown && (
                  <View style={styles.feeBreakdown}>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabel}>{tr("pos.goods_vat_incl")}</Text>
                      <Text style={styles.feeVal}>{THB(omiseBreakdown.goods)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabelMuted}>{tr("pos.vat_7_pct_incl")}</Text>
                      <Text style={styles.feeValMuted}>{THB(omiseBreakdown.vat)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabel}>{tr("pos.processing_fee_3_65_pct")}</Text>
                      <Text style={styles.feeVal}>{THB(omiseBreakdown.fee)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabelMuted}>{tr("pos.vat_7_pct_on_fee")}</Text>
                      <Text style={styles.feeValMuted}>{THB(omiseBreakdown.feeVat)}</Text>
                    </View>
                    <View style={[styles.feeRow, styles.feeRowTotal]}>
                      <Text style={styles.feeTotalLabel}>{tr("pos.total_charged")}</Text>
                      <Text style={styles.feeTotalVal}>{THB(omiseBreakdown.total)}</Text>
                    </View>
                  </View>
                )}

                {!omiseBreakdown && <Text style={styles.beamAmount}>{THB(total)}</Text>}
              </View>
            ) : method === PAYMENT_METHODS.BEAM_CARD ? (
              <View style={styles.beamPane} testID="beamcard-pane">
                {/* Header */}
                <View style={styles.beamHeader}>
                  <View style={styles.beamLogoBox}>
                    <Ionicons name="card-outline" size={28} color={C.brand} />
                  </View>
                  <View style={{ flex: 1 }}>
                    <Text style={styles.beamTitle}>{tr("pos.card_beam")}</Text>
                    <Text style={styles.beamSub}>{tr("pos.visa_mastercard_jcb_scan_to_pay")}</Text>
                  </View>
                </View>

                {beamCardStatus === "idle" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="qr-code-outline" size={72} color={C.lineStrong} />
                    <Text style={styles.beamIdleText}>
                      {tr("pos.tap_generate_card_qr_hint")}
                    </Text>
                  </View>
                )}

                {beamCardStatus === "loading" && (
                  <View style={styles.beamIdleBox}>
                    <ActivityIndicator size="large" color={C.brand} />
                    <Text style={styles.beamIdleText}>{tr("pos.generating_payment_link")}</Text>
                  </View>
                )}

                {beamCardStatus === "pending" && beamCardQrImage && (
                  <View style={styles.beamQrBox}>
                    <Image
                      source={{ uri: beamCardQrImage }}
                      style={styles.beamQrImage}
                      resizeMode="contain"
                    />
                    <View style={styles.beamWaiting}>
                      <ActivityIndicator size="small" color={C.brand} />
                      <Text style={styles.beamWaitingText}>{tr("pos.waiting_for_card_payment")}</Text>
                    </View>
                    <TouchableOpacity
                      style={styles.beamCancelBtn}
                      onPress={resetBeamCard}
                      testID="beamcard-cancel"
                    >
                      <Text style={styles.beamCancelText}>{tr("pos.cancel")}</Text>
                    </TouchableOpacity>
                  </View>
                )}

                {beamCardStatus === "failed" && (
                  <View style={styles.beamIdleBox}>
                    <Ionicons name="alert-circle-outline" size={48} color={C.danger} />
                    <Text style={[styles.beamIdleText, { color: C.danger }]}>{beamCardError || tr("pos.payment_failed")}</Text>
                    <TouchableOpacity style={styles.beamRetryBtn} onPress={resetBeamCard}>
                      <Text style={styles.beamRetryText}>{tr("pos.try_again")}</Text>
                    </TouchableOpacity>
                  </View>
                )}

                {/* Fee + VAT breakdown so the cashier can explain the surcharge */}
                {beamCardBreakdown && (
                  <View style={styles.feeBreakdown}>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabel}>{tr("pos.goods_vat_incl")}</Text>
                      <Text style={styles.feeVal}>{THB(beamCardBreakdown.goods)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabelMuted}>{tr("pos.vat_7_pct_incl")}</Text>
                      <Text style={styles.feeValMuted}>{THB(beamCardBreakdown.vat)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabel}>{tr("pos.processing_fee")}</Text>
                      <Text style={styles.feeVal}>{THB(beamCardBreakdown.fee)}</Text>
                    </View>
                    <View style={styles.feeRow}>
                      <Text style={styles.feeLabelMuted}>{tr("pos.vat_7_pct_on_fee")}</Text>
                      <Text style={styles.feeValMuted}>{THB(beamCardBreakdown.feeVat)}</Text>
                    </View>
                    <View style={[styles.feeRow, styles.feeRowTotal]}>
                      <Text style={styles.feeTotalLabel}>{tr("pos.total_charged")}</Text>
                      <Text style={styles.feeTotalVal}>{THB(beamCardBreakdown.total)}</Text>
                    </View>
                  </View>
                )}

                {!beamCardBreakdown && <Text style={styles.beamAmount}>{THB(total)}</Text>}
              </View>
            ) : method === PAYMENT_METHODS.EDC ? (
              <View style={styles.edcPane} testID="edc-pane">
                <View style={styles.edcHeroRow}>
                  <View style={styles.edcDeviceGroup}>
                    <Ionicons name="tablet-landscape" size={64} color={C.ink} />
                    <Ionicons name="phone-portrait-outline" size={40} color={C.ink} />
                  </View>
                  <View style={styles.edcArrowWrap}>
                    <View style={styles.edcArrowLine} />
                    <Text style={styles.edcArrowLabel}>{tr("pos.send_data")}</Text>
                  </View>
                  <Ionicons name="print" size={64} color={C.brand} />
                </View>
                <Text style={styles.edcTitle}>
                  {tr("pos.connect_brave_pos_with_electronic_data")}
                </Text>
                <View style={styles.edcByRow}>
                  <Text style={styles.edcBy}>{tr("pos.by_provider")}</Text>
                  <View style={[styles.kbankLogoPill, { backgroundColor: "#138F2D" }]}>
                    <Text style={styles.kbankLogoText}>{tr("pos.kbank")}</Text>
                  </View>
                </View>
                <Ionicons name="phone-portrait-outline" size={32} color={C.ink2} style={{ marginTop: 4 }} />
                <TouchableOpacity style={styles.edcRegister} testID="edc-register">
                  <Text style={styles.edcRegisterText}>{tr("pos.apply_for_service_alt")}</Text>
                </TouchableOpacity>
              </View>
            ) : method === PAYMENT_METHODS.CUSTOM ? (
              <View style={styles.customPane} testID="custom-pane">
                <View style={styles.customRefRow}>
                  <Text style={styles.customRefLabel}>{tr("pos.order_ref")}</Text>
                  <TextInput
                    placeholder={tr("pos.optional")}
                    style={styles.customRefInput}
                    value={orderRef}
                    onChangeText={setOrderRef}
                    placeholderTextColor={C.ink3}
                    testID="custom-order-ref"
                  />
                </View>
                <View style={styles.customAmountRow}>
                  <Text style={styles.customAmountLabel}>{tr("common.amount")}</Text>
                  <Text style={styles.customAmountVal}>{THB(total)}</Text>
                </View>
                {customOptions === null ? (
                  <ActivityIndicator color={C.brand} testID="custom-loading" />
                ) : customOptions.length === 0 ? (
                  <Text style={styles.customEmpty} testID="custom-empty">
                    {tr("pos.no_custom_payment_types")}
                  </Text>
                ) : (
                  <View style={styles.customGrid}>
                    {customOptions.map((opt) => (
                      <TouchableOpacity
                        key={opt}
                        style={[styles.customOption, customPick === opt && styles.customOptionActive]}
                        onPress={() => setCustomPick(opt)}
                        testID={`custom-${opt}`}
                      >
                        <View style={[styles.radio, customPick === opt && styles.radioActive]}>
                          {customPick === opt && <View style={styles.radioInner} />}
                        </View>
                        <Text style={styles.customOptionText}>{opt}</Text>
                      </TouchableOpacity>
                    ))}
                  </View>
                )}
              </View>
            ) : method === PAYMENT_METHODS.CREDIT ? (
              <ScrollView style={{ flex: 1 }} contentContainerStyle={styles.creditPane} testID="credit-pane">
                {/* TODO: consider using THB(total) here for consistency; currently "THB" is a separate label */}
                <View style={styles.creditAmtRow}>
                  <Text style={styles.creditAmtLabel}>{tr("pos.thb")}</Text>
                  <Text style={styles.creditAmtVal}>{total.toFixed(2)}</Text>
                </View>
                {/* Blacked out in the session replay (lib/logrocket). */}
                <View {...redactProps}>
                  <TextInput
                    placeholder={tr("pos.card_number_last_4_digits")}
                    placeholderTextColor={C.ink3}
                    style={styles.creditInput}
                    value={cardLast4}
                    onChangeText={(v) => setCardLast4(v.replace(/[^0-9]/g, "").slice(0, 4))}
                    maxLength={4}
                    keyboardType="number-pad"
                    testID="card-last4"
                  />
                </View>
                <Text style={styles.creditDivider}>{tr("pos.choose_card_type")}</Text>
                <View style={styles.creditGrid}>
                  {[
                    { k: "VISA", icon: "card" as const, color: "#1A1F71" },
                    { k: "MASTER CARD", icon: "card" as const, color: "#EB001B" },
                    { k: "JCB", icon: "card" as const, color: "#0E4C96" },
                    { k: "Union Pay", icon: "card" as const, color: "#E21836" },
                  ].map((c) => (
                    <TouchableOpacity
                      key={c.k}
                      style={[styles.creditOption, cardType === c.k && styles.creditOptionActive]}
                      onPress={() => setCardType(c.k)}
                      testID={`card-${c.k}`}
                    >
                      <View style={[styles.radio, cardType === c.k && styles.radioActive]}>
                        {cardType === c.k && <View style={styles.radioInner} />}
                      </View>
                      <Ionicons name={c.icon} size={18} color={c.color} style={{ marginHorizontal: 6 }} />
                      <Text style={styles.creditOptionText}>{c.k}</Text>
                    </TouchableOpacity>
                  ))}
                </View>
                <Text style={styles.creditDivider}>{tr("pos.or_choose_bank")}</Text>
                <View style={styles.creditGrid}>
                  {[
                    { k: "WELFARE", th: "บัตรสวัสดิการแห่งรัฐ", color: "#3B82F6" },
                    { k: "BAY", th: "กรุงศรีอยุธยา", color: C.warn },
                    { k: "BBL", th: "กรุงเทพ", color: "#0EA5E9" },
                    { k: "KTC", th: "กรุงไทย", color: "#06B6D4" },
                  ].map((b) => (
                    <TouchableOpacity
                      key={b.k}
                      style={[styles.creditOption, bankPick === b.k && styles.creditOptionActive]}
                      onPress={() => setBankPick(b.k)}
                      testID={`bank-${b.k}`}
                    >
                      <View style={[styles.radio, bankPick === b.k && styles.radioActive]}>
                        {bankPick === b.k && <View style={styles.radioInner} />}
                      </View>
                      <View style={[styles.bankBadge, { backgroundColor: b.color }]}>
                        <Text style={styles.bankBadgeText}>{b.k[0]}</Text>
                      </View>
                      <View style={{ flex: 1 }}>
                        <Text style={styles.creditOptionText} numberOfLines={1}>{b.th}</Text>
                        <Text style={styles.bankSubText}>{b.k}</Text>
                      </View>
                    </TouchableOpacity>
                  ))}
                </View>
              </ScrollView>
            ) : null}
              </ScrollView>
              )}

              {/* Cash is laid out fixed, not scrolled: the tenders, "Other
                  amount" and the change owed all have to be reachable without
                  a swipe. The keypad is the only optional part, so it is the
                  only part allowed to scroll. */}
              {method === PAYMENT_METHODS.CASH && (
                <View style={styles.cashFixed} testID="cash-pane">
                  {!showPad && (
                  <View style={styles.quickGrid}>
                    {tenders.map((t) => {
                      const on = amount !== "" && parseFloat(amount) === t;
                      return (
                        <TouchableOpacity
                          key={t}
                          style={[styles.qk, dense && { height: 50 }, on && styles.qkOn]}
                          onPress={() => {
                            setAmount(String(t));
                            setShowPad(false);
                          }}
                          testID={`tender-${t}`}
                        >
                          <Money style={[styles.qkText, on && styles.qkTextOn]}>
                            {`฿${t.toLocaleString("en-US")}`}
                          </Money>
                        </TouchableOpacity>
                      );
                    })}
                  </View>
                  )}
                  <View style={[styles.quickGrid, !showPad && { marginTop: 10 }]}>
                    <TouchableOpacity
                      style={[
                        styles.qk,
                        { flexBasis: "46%" },
                        dense && { height: 50 },
                        amount !== "" && parseFloat(amount) === total && styles.qkOn,
                      ]}
                      onPress={() => {
                        setAmount(String(total));
                        setShowPad(false);
                      }}
                      testID="tender-exact"
                    >
                      <Money
                        style={[
                          styles.qkText,
                          amount !== "" && parseFloat(amount) === total && styles.qkTextOn,
                        ]}
                      >
                        {`Exact ${THB(total)}`}
                      </Money>
                    </TouchableOpacity>
                    <TouchableOpacity
                      style={[styles.qk, { flexBasis: "46%" }, dense && { height: 50 }, showPad && styles.qkOn]}
                      onPress={() => {
                        setShowPad((v) => {
                          if (!v) setAmount("");
                          return !v;
                        });
                      }}
                      testID="tender-other"
                    >
                      <Text
                        style={[styles.qkText, showPad && styles.qkTextOn, { fontWeight: "600" }]}
                      >
                        {tr("pos.other_amount")}
                      </Text>
                    </TouchableOpacity>
                  </View>

                  {/* Keypad — only when the chips don't cover what was handed
                      over, so the common case stays two taps. */}
                  {showPad && (
                    <ScrollView style={styles.padScroll} showsVerticalScrollIndicator={false}>
                      <View style={styles.padDisplay}>
                        <Text style={styles.padDisplayLbl}>{tr("pos.thb")}</Text>
                        <Money style={styles.padDisplayVal} testID="amount-display">
                          {amount || "0"}
                        </Money>
                      </View>
                      <View style={styles.padGrid}>
                        {["7", "8", "9", "4", "5", "6", "1", "2", "3", "0", ".", "back"].map(
                          (k) => (
                            <TouchableOpacity
                              key={k}
                              style={[styles.padBtn, dense && { height: 46 }]}
                              onPress={() => onKey(k)}
                              testID={`pad-${k}`}
                            >
                              {k === "back" ? (
                                <Ionicons
                                  name="backspace-outline"
                                  size={22}
                                  color={C.ink2}
                                />
                              ) : (
                                <Money style={styles.padText}>{k}</Money>
                              )}
                            </TouchableOpacity>
                          ),
                        )}
                      </View>
                      <TouchableOpacity
                        style={styles.padClear}
                        onPress={() => onKey("clear")}
                        testID="pad-clear"
                      >
                        <Text style={styles.padClearText}>{tr("pos.clear")}</Text>
                      </TouchableOpacity>
                    </ScrollView>
                  )}

                  <View style={[styles.tender, dense && { marginTop: 12, paddingVertical: 12, gap: 8 }]}>
                    {!showPad && (
                      <View style={styles.tenderRow}>
                        <Text style={styles.tenderLbl}>{tr("pos.received")}</Text>
                        <Money style={styles.tenderVal}>
                          {amount ? THB(parseFloat(amount) || 0) : "—"}
                        </Money>
                      </View>
                    )}
                    <View style={[styles.tenderRow, !showPad && styles.tenderChange]}>
                      <Text style={styles.tenderChangeLbl}>{tr("pos.change_to_give")}</Text>
                      <Money style={[styles.tenderChangeVal, dense && { fontSize: 26 }]} numberOfLines={1}>
                        {THB(change)}
                      </Money>
                    </View>
                  </View>
                </View>
              )}


              {beamQrWaiting && method !== PAYMENT_METHODS.BEAM && (
                <Text style={styles.beamWaitingHint} testID="beam-still-waiting">
                  {tr("pos.beam_qr_still_waiting")}
                </Text>
              )}

              {/* ── Footer ── */}
              <View style={[styles.payFoot, dense && { padding: 14 }]}>
                <Btn
                  label={tr("common.back")}
                  icon="arrow-back"
                  height={dense ? 52 : 60}
                  onPress={closePayment}
                  style={{ flexGrow: 0, flexShrink: 0, width: isNarrow ? 122 : 170 }}
                />
                <Btn
                  label={confirmLabel}
                  variant="blue"
                  height={dense ? 52 : 60}
                  disabled={!canConfirm}
                  onPress={handleConfirmPayment}
                  style={{ flex: 1 }}
                  textStyle={{ fontSize: isNarrow ? 15 : 17 }}
                  testID="confirm-payment-right"
                />
              </View>
            </View>
          </View>
        </View>
      </View>
    </Modal>
  );
}

// ---- Add-on picker ----
// Opens when a product with add-on categories is tapped (or a line's Add-ons
// row is pressed).  One section per category; a category that allows only
// one pick behaves like radio buttons, the rest use + / −.  Required
// categories come first, and Add stays off until every minimum is met.  Picks are per unit of the line.
function AddOnPickerModal({
  pick,
  onClose,
  onConfirm,
}: {
  pick: { product: Product; cats: AddOnCategory[]; line?: CartItem };
  onClose: () => void;
  onConfirm: (picks: AddOnPick[]) => void;
}) {
  useT();
  // Mounted only while open, so each opening starts from the line's picks.
  const [picks, setPicks] = useState<AddOnPick[]>(
    () => (pick.line?.add_ons || []).map((a) => ({ ...a })),
  );

  const qtyOf = (id: string) => picks.find((p) => p.add_on_id === id)?.qty || 0;
  const setQtyOf = (cat: AddOnCategory, id: string, qty: number) => {
    const a = cat.add_ons.find((x) => x.id === id)!;
    setPicks((cur) => {
      // A one-pick category: choosing one replaces the other.
      let next = cat.max_select === 1 && qty > 0
        ? cur.filter((p) => !cat.add_ons.some((x) => x.id === p.add_on_id))
        : cur.filter((p) => p.add_on_id !== id);
      if (qty > 0) next = [...next, { add_on_id: id, name: a.name, price: a.price, qty }];
      return next;
    });
  };
  // Required categories first (as Toast / Square prompt them), otherwise the
  // backoffice order; Array.sort is stable.
  const cats = [...pick.cats].sort((a, b) => Number(b.min_select > 0) - Number(a.min_select > 0));
  const unmet = unmetCategory(cats, picks);
  const unit = pick.product.price + picks.reduce((s, p) => s + p.price * p.qty, 0);
  const rule = (c: AddOnCategory) =>
    c.min_select > 0
      ? c.max_select && c.max_select !== c.min_select
        ? tr("pos.add_ons_required_range", { min: c.min_select, max: c.max_select })
        : tr("pos.add_ons_required", { n: c.min_select })
      : c.max_select
        ? tr("pos.add_ons_up_to", { n: c.max_select })
        : tr("pos.add_ons_optional");

  return (
    <Modal visible transparent animationType="fade" onRequestClose={onClose}>
      <View style={styles.overlay}>
        <View style={[styles.itemModal, { maxWidth: 520, maxHeight: "90%" }]} testID="addon-picker">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={onClose} testID="addon-picker-close">
              <Ionicons name="chevron-back" size={26} color={C.brand} />
            </TouchableOpacity>
            <Text style={styles.modalTitle} numberOfLines={1}>
              {pick.product.name}
            </Text>
            <View style={{ width: 26 }} />
          </View>
          <ScrollView style={{ flexGrow: 0 }} contentContainerStyle={{ paddingBottom: 8 }}>
            {cats.map((cat) => {
              const full = !canAddIn(cat, picks);
              const one = cat.max_select === 1;
              return (
                <View key={cat.id} style={styles.addOnSection}>
                  <View style={styles.addOnSectionHead}>
                    <Text style={styles.addOnSectionTitle} numberOfLines={1}>{cat.name}</Text>
                    <Text
                      style={[styles.addOnRule, cat.min_select > 0 && pickedIn(cat, picks) < cat.min_select && { color: C.danger }]}
                    >
                      {rule(cat)}
                    </Text>
                  </View>
                  {cat.add_ons.map((a) => {
                    const q = qtyOf(a.id);
                    const price = a.price ? `+${THB(a.price)}` : tr("pos.discount_free");
                    if (one) {
                      return (
                        <TouchableOpacity
                          key={a.id}
                          style={[styles.discOption, q > 0 && styles.discOptionOn]}
                          onPress={() => setQtyOf(cat, a.id, q > 0 && cat.min_select === 0 ? 0 : 1)}
                          testID={`addon-option-${a.id}`}
                        >
                          <Text style={[styles.discOptionText, { flex: 1 }, q > 0 && { color: C.brand }]} numberOfLines={2}>
                            {a.name}
                          </Text>
                          <Text style={styles.discOptionDetail}>{price}</Text>
                          {q > 0 && <Ionicons name="checkmark" size={18} color={C.brand} style={{ marginLeft: 8 }} />}
                        </TouchableOpacity>
                      );
                    }
                    return (
                      <View key={a.id} style={[styles.discOption, q > 0 && styles.discOptionOn]}>
                        <Text style={[styles.discOptionText, { flex: 1 }, q > 0 && { color: C.brand }]} numberOfLines={2}>
                          {a.name}
                        </Text>
                        <Text style={[styles.discOptionDetail, { marginRight: 10 }]}>{price}</Text>
                        <View style={styles.itemStepper}>
                          <TouchableOpacity
                            style={[styles.itemStepBtn, q === 0 && { opacity: 0.35 }]}
                            disabled={q === 0}
                            onPress={() => setQtyOf(cat, a.id, q - 1)}
                            testID={`addon-dec-${a.id}`}
                          >
                            <Ionicons name="remove" size={18} color={C.ink} />
                          </TouchableOpacity>
                          <Text style={styles.itemStepVal}>{q}</Text>
                          <TouchableOpacity
                            style={[styles.itemStepBtn, full && { opacity: 0.35 }]}
                            disabled={full}
                            onPress={() => setQtyOf(cat, a.id, q + 1)}
                            testID={`addon-inc-${a.id}`}
                          >
                            <Ionicons name="add" size={18} color={C.ink} />
                          </TouchableOpacity>
                        </View>
                      </View>
                    );
                  })}
                </View>
              );
            })}
          </ScrollView>
          <TouchableOpacity
            style={[styles.doneBtn, unmet && { opacity: 0.45 }]}
            disabled={!!unmet}
            onPress={() => onConfirm(cleanPicks(picks))}
            testID="addon-picker-confirm"
          >
            <Text style={styles.doneBtnText}>
              {unmet
                ? tr("pos.add_ons_choose_from", { name: unmet.name })
                : `${pick.line ? tr("pos.add_ons_save") : tr("pos.add_ons_add")} · ${THB(unit)}`}
            </Text>
          </TouchableOpacity>
        </View>
      </View>
    </Modal>
  );
}

// ---------- Cart Item Modal (per-line quantity + discount) ----------
// With `presets` null (the branch doesn't use discount presets) this is the
// plain ฿/% discount box. With presets it is a dropdown of the backoffice's
// discount types for this product, ending in "Other": the same ฿/% box, but
// it will not save without a reason — the backend reports those to SeaTalk.
function CartItemModal({
  item,
  presets,
  cart,
  addOnCats,
  onEditAddOns,
  onClose,
  onSave,
  onRemove,
}: {
  item: CartItem | null;
  presets: DiscountPreset[] | null;
  cart: CartItem[];
  /** The add-on categories of this line's product; the Add-ons row shows only with some. */
  addOnCats?: AddOnCategory[];
  onEditAddOns: (line: CartItem) => void;
  onClose: () => void;
  onSave: (
    pid: string,
    qty: number,
    discount: number,
    choice: DiscountChoice,
    auto?: { off: string[]; shown: string[] },
  ) => void;
  onRemove: (pid: string) => void;
}) {
  useT(); // re-render this screen when the language changes
  const [qty, setQty] = useState(1);
  const [disc, setDisc] = useState("");
  const [discMode, setDiscMode] = useState<"thb" | "pct">("thb");
  // "" = no discount, a preset's id, or DISCOUNT_OTHER.
  const [choiceId, setChoiceId] = useState("");
  const [reason, setReason] = useState("");
  const [pickerOpen, setPickerOpen] = useState(false);
  const [presetQuery, setPresetQuery] = useState("");
  // A free item from a category: which of its products the customer gets.
  const [freePick, setFreePick] = useState("");
  // Automatic free items (dry ice) switched off for this line. A toggle of
  // its own beside the line's promotion: picking one never touches the other.
  const [autoOff, setAutoOff] = useState<string[]>([]);

  useEffect(() => {
    if (item) {
      setFreePick(item.free_pick || "");
      setAutoOff(item.auto_off || []);
      setQty(item.qty);
      setDisc(item.discount ? String(item.discount) : "");
      // Percent is what a cashier is normally given ("10% off"), so that is
      // the default for a fresh discount. A discount already on the line is
      // stored in baht — stay in baht for it, or the saved 119.60 would be
      // re-read as 119.6% and wipe the line.
      setDiscMode(item.discount ? "thb" : "pct");
      // A discount saved before presets were switched on has no type: it was
      // typed by hand, which is what "Other" is. A combination or free item
      // can sit on a line at ฿0, so the preset id wins over the amount.
      setChoiceId(
        item.discount_type_id && item.discount_type_id !== DISCOUNT_OTHER
          ? item.discount_type_id
          : item.discount
            ? DISCOUNT_OTHER
            : "",
      );
      setReason(item.discount_reason || "");
      setPickerOpen(false);
      setPresetQuery("");
    }
  }, [item]);

  if (!item) return null;

  // A free item's own line: nothing to edit, only to take off the bill.
  if (item.free_of) {
    const earnedBy = cart.find((c) => c.product_id === item.free_of);
    return (
      <Modal visible transparent animationType="fade" onRequestClose={onClose}>
        <View style={styles.overlay}>
          <View style={styles.itemModal} testID="cart-item-modal">
            <View style={styles.modalHeader}>
              <TouchableOpacity onPress={onClose} testID="close-item-modal">
                <Ionicons name="chevron-back" size={26} color={C.brand} />
              </TouchableOpacity>
              <Text style={styles.modalTitle} numberOfLines={1}>
                {item.name}
              </Text>
              {/* A free line the till added by itself is read-only: it can't
                  be taken off, only looked at. */}
              {item.auto ? (
                <View style={{ width: 22 }} />
              ) : (
              <TouchableOpacity onPress={() => onRemove(item.product_id)} testID="item-modal-remove">
                <Ionicons name="trash-outline" size={22} color={C.danger} />
              </TouchableOpacity>
              )}
            </View>
            <View style={styles.discReasonWrap}>
              <Text style={styles.itemRowLabel}>
                {tr("pos.discount_free_line", {
                  qty: item.qty,
                  discount: item.discount_label || "",
                  product: earnedBy?.name || "",
                })}
              </Text>
              <Text style={styles.discOptionDetail} testID={item.auto ? "item-modal-auto-note" : undefined}>
                {item.auto
                  ? `${tr("pos.auto_free_by", { discount: item.discount_label || "" })}\n${tr(
                      "pos.auto_free_change",
                      { product: earnedBy?.name || "" },
                    )}`
                  : tr("pos.discount_free_line_remove")}
              </Text>
            </View>
            <TouchableOpacity style={styles.doneBtn} onPress={onClose} testID="item-modal-save">
              <Text style={styles.doneBtnText}>{tr("admin.close")}</Text>
            </TouchableOpacity>
          </View>
        </View>
      </Modal>
    );
  }

  const usingPresets = presets !== null;
  // The cart as it would be with this line's edited quantity — what a
  // combination is matched and previewed against.
  const cartNow = cart.map((c) => (c.product_id === item.product_id ? { ...c, qty } : c));
  const bill = billBeforeDiscounts(cartNow);
  const offered = (presets || []).filter((p) => {
    // Applied by the till on its own (dry ice): never the cashier's pick.
    if (isAuto(p)) return false;
    // Not offered until the bill (before discounts) reaches the minimum.
    if (!meetsPromoMinimum(p, bill)) return false;
    if (isCombo(p)) {
      // Only once the rest of the combination is in the cart: offering one
      // the cashier can't complete would just be a dead entry.
      return (
        p.conditions!.some((r) => r.product_ids.includes(baseProductId(item))) &&
        comboSetsWith(cartNow, p, item.product_id) > 0
      );
    }
    return p.all_products || p.product_ids.includes(baseProductId(item));
  });
  // The automatic free items this line qualifies for: on unless switched off.
  const autoOffered = (presets || []).filter(
    (p) =>
      isAuto(p) &&
      meetsPromoMinimum(p, bill) &&
      (p.all_products || p.product_ids.includes(baseProductId(item))),
  );
  const autoOn = autoOffered.filter((p) => !autoOff.includes(p.id));
  const toggleAuto = (id: string) =>
    setAutoOff((off) => (off.includes(id) ? off.filter((x) => x !== id) : [...off, id]));
  const preset = offered.find((p) => p.id === choiceId);
  // The search narrows the presets only: "No discount" and "Other" stay put,
  // so a cashier can never search their way out of either.
  const needle = presetQuery.trim().toLowerCase();
  const shown = needle ? offered.filter((p) => p.name.toLowerCase().includes(needle)) : offered;
  const isOther = !usingPresets || choiceId === DISCOUNT_OTHER;

  // Add-ons are part of the line (lib/addOns).
  const gross = lineGross({ ...item, qty });
  const entered = Math.max(0, parseFloat(disc) || 0);
  // Resolve the choice into an absolute ฿ amount (the cart stores ฿).
  let discAmount: number;
  if (isOther) {
    discAmount =
      discMode === "pct" ? Math.min(gross, (gross * entered) / 100) : Math.min(gross, entered);
  } else if (!choiceId) {
    discAmount = 0;
  } else if (preset && isFree(preset)) {
    // The free product carries the ฿0 on its own line; this one is unchanged.
    discAmount = 0;
  } else if (preset) {
    // Exactly what the cart will get once this is saved: a combination's
    // share, a percentage on the new quantity, and any per-bill cap.
    const applied = reconcileDiscounts(
      cartNow.map((c) =>
        c.product_id === item.product_id
          ? { ...c, discount: undefined, discount_type_id: preset.id, discount_label: preset.name }
          : c,
      ),
      presets,
    );
    discAmount = applied.find((c) => c.product_id === item.product_id)?.discount || 0;
  } else {
    // The line's preset has since been removed in the backoffice: keep what
    // the cashier already applied rather than silently dropping it.
    discAmount = Math.min(gross, item.discount || 0);
  }
  const lineTotal = Math.max(0, gross - discAmount);
  const discPct = gross > 0 ? (discAmount / gross) * 100 : 0;

  const reasonMissing = usingPresets && isOther && discAmount > 0 && !reason.trim();
  const pickMissing =
    !!preset && picksFree(preset) && !preset.free_choices!.some((c) => c.id === freePick);
  const cantSave = reasonMissing || pickMissing;

  const choiceLabel = [
    !choiceId
      ? tr("pos.discount_none")
      : choiceId === DISCOUNT_OTHER
        ? tr("pos.discount_other")
        : preset?.name || item.discount_label || tr("pos.discount_other"),
    // The automatic free items that are on ride along: "Staff 20% + Dry ice ✓".
    ...autoOn.map((p) => `${p.name} ✓`),
  ].join(" + ");

  const presetValue = (p: DiscountPreset) => {
    if (isFree(p)) {
      const what =
        p.free_product?.name || tr("pos.discount_free_any", { category: p.free_category_name || "" });
      return `${tr("pos.discount_free")} ${what} ×${p.free_qty || 1} ${tr("pos.discount_free_each")}`;
    }
    const v = p.kind === "percent" ? `${p.value % 1 === 0 ? p.value : p.value.toFixed(2)}%` : THB(p.value);
    return isCombo(p) ? `${v} ${tr("pos.discount_off_set")}` : v;
  };

  const save = () => {
    if (cantSave) return;
    let choice: DiscountChoice = {};
    if (usingPresets) {
      if (choiceId === DISCOUNT_OTHER) {
        choice = {
          discount_type_id: DISCOUNT_OTHER,
          discount_label: DISCOUNT_OTHER_LABEL,
          discount_reason: reason.trim(),
        };
      } else if (choiceId) {
        choice = {
          discount_type_id: choiceId,
          discount_label: preset?.name || item.discount_label,
          free_pick: preset && picksFree(preset) ? freePick : undefined,
        };
      }
    }
    onSave(item.product_id, qty, discAmount, choice, {
      off: autoOff,
      shown: autoOffered.map((p) => p.id),
    });
  };

  const pick = (id: string) => {
    if (id !== choiceId) setFreePick("");
    setChoiceId(id);
    setPickerOpen(false);
    setPresetQuery("");
    if (id === DISCOUNT_OTHER && choiceId !== DISCOUNT_OTHER) {
      setDisc("");
      setDiscMode("pct");
    }
  };

  // The hand-typed ฿/% box: the whole discount UI without presets, and the
  // "Other" entry with them.
  const discInputs = (
    <View style={styles.itemDiscControls}>
      <View style={styles.discModeToggle}>
        <TouchableOpacity
          style={[styles.discModeBtn, discMode === "thb" && styles.discModeBtnActive]}
          onPress={() => setDiscMode("thb")}
          testID="item-discount-mode-thb"
        >
          <Text
            style={[styles.discModeText, discMode === "thb" && styles.discModeTextActive]}
          >
            ฿
          </Text>
        </TouchableOpacity>
        <TouchableOpacity
          style={[styles.discModeBtn, discMode === "pct" && styles.discModeBtnActive]}
          onPress={() => setDiscMode("pct")}
          testID="item-discount-mode-pct"
        >
          <Text
            style={[styles.discModeText, discMode === "pct" && styles.discModeTextActive]}
          >
            %
          </Text>
        </TouchableOpacity>
      </View>
      <TextInput
        style={styles.itemDiscInput}
        value={disc}
        onChangeText={(t) => setDisc(t.replace(/[^0-9.]/g, ""))}
        keyboardType="decimal-pad"
        placeholder={discMode === "pct" ? "0%" : "0.00"}
        placeholderTextColor={C.lineStrong}
        testID="item-discount-input"
      />
    </View>
  );

  const detailsOf = (p: DiscountPreset) =>
    presetDetails(p, {
      until: tr("pos.discount_until"),
      from: tr("pos.discount_from"),
      minBill: tr("pos.discount_min_bill"),
      maxOff: tr("pos.discount_max_off"),
    });

  const option = (
    id: string,
    label: string,
    detail: string | null,
    testID: string,
    sub?: string,
  ) => {
    const on = choiceId === id;
    return (
      <TouchableOpacity
        key={id || "none"}
        style={[styles.discOption, on && styles.discOptionOn]}
        onPress={() => pick(id)}
        testID={testID}
      >
        <View style={{ flex: 1, minWidth: 0 }}>
          <Text style={[styles.discOptionText, on && { color: C.brand }]} numberOfLines={1}>
            {label}
          </Text>
          {sub ? (
            <Text style={styles.discOptionSub} numberOfLines={2}>
              {sub}
            </Text>
          ) : null}
        </View>
        {detail ? <Text style={styles.discOptionDetail}>{detail}</Text> : null}
        {on && <Ionicons name="checkmark" size={18} color={C.brand} style={{ marginLeft: 8 }} />}
      </TouchableOpacity>
    );
  };

  return (
    <Modal visible transparent animationType="fade" onRequestClose={onClose}>
      <KeyboardAvoidingView
        behavior={Platform.OS === "ios" ? "padding" : undefined}
        style={styles.overlay}
      >
        <View style={styles.itemModal} testID="cart-item-modal">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={onClose} testID="close-item-modal">
              <Ionicons name="chevron-back" size={26} color={C.brand} />
            </TouchableOpacity>
            <Text style={styles.modalTitle} numberOfLines={1}>
              {item.name}
            </Text>
            <TouchableOpacity onPress={() => onRemove(item.product_id)} testID="item-modal-remove">
              <Ionicons name="trash-outline" size={22} color={C.danger} />
            </TouchableOpacity>
          </View>

          <View style={styles.itemRow}>
            <Text style={styles.itemRowLabel}>{tr("common.quantity")}</Text>
            <View style={styles.itemStepper}>
              <TouchableOpacity
                style={styles.itemStepBtn}
                onPress={() => setQty((q) => Math.max(1, q - 1))}
                testID="item-qty-dec"
              >
                <Ionicons name="remove" size={20} color={C.ink} />
              </TouchableOpacity>
              <Text style={styles.itemStepVal}>{qty}</Text>
              <TouchableOpacity
                style={styles.itemStepBtn}
                onPress={() => setQty((q) => q + 1)}
                testID="item-qty-inc"
              >
                <Ionicons name="add" size={20} color={C.ink} />
              </TouchableOpacity>
            </View>
          </View>

          {addOnCats?.length ? (
            <TouchableOpacity
              style={styles.itemRow}
              onPress={() => onEditAddOns(item)}
              testID="item-modal-addons"
            >
              <Text style={styles.itemRowLabel}>{tr("pos.add_ons")}</Text>
              <View style={{ flexDirection: "row", alignItems: "center", flexShrink: 1, marginLeft: 12 }}>
                <Text style={styles.discOptionDetail} numberOfLines={2}>
                  {item.add_ons?.length
                    ? item.add_ons.map((a) => (a.qty > 1 ? `${a.qty}× ${a.name}` : a.name)).join(", ")
                    : tr("pos.add_ons_none")}
                </Text>
                <Ionicons name="chevron-forward" size={18} color={C.ink3} style={{ marginLeft: 6 }} />
              </View>
            </TouchableOpacity>
          ) : null}

          {usingPresets ? (
            <>
              <View style={styles.itemRow}>
                <Text style={styles.itemRowLabel}>{tr("common.discount")}</Text>
                <TouchableOpacity
                  style={[styles.discSelect, pickerOpen && styles.discSelectOpen]}
                  onPress={() => setPickerOpen((v) => !v)}
                  testID="item-discount-select"
                >
                  <Text style={styles.discSelectText} numberOfLines={1}>
                    {choiceLabel}
                  </Text>
                  <Ionicons
                    name={pickerOpen ? "chevron-up" : "chevron-down"}
                    size={18}
                    color={pickerOpen ? C.brand : C.ink3}
                  />
                </TouchableOpacity>
              </View>
              {preset && !pickerOpen && !!detailsOf(preset) && (
                <View style={styles.discChosenDetails}>
                  <Text style={styles.discOptionSub}>{detailsOf(preset)}</Text>
                </View>
              )}
              {pickerOpen && (
                <View style={styles.discOptions}>
                  {offered.length > 0 && (
                    <SearchField
                      height={40}
                      value={presetQuery}
                      onChangeText={setPresetQuery}
                      placeholder={tr("pos.discount_search")}
                      style={styles.discSearch}
                      testID="item-discount-search"
                    />
                  )}
                  <ScrollView keyboardShouldPersistTaps="handled">
                    {/* Automatic free items: ticks of their own, kept
                        alongside whatever promotion is picked below. */}
                    {autoOffered.map((p) => {
                      const on = !autoOff.includes(p.id);
                      return (
                        <TouchableOpacity
                          key={`auto-${p.id}`}
                          style={[styles.discOption, on && styles.discOptionOn]}
                          onPress={() => toggleAuto(p.id)}
                          testID={`item-discount-auto-${p.id}`}
                          accessibilityRole="checkbox"
                          accessibilityState={{ checked: on }}
                        >
                          <Ionicons
                            name={on ? "checkbox" : "square-outline"}
                            size={20}
                            color={on ? C.brand : C.ink3}
                            style={{ marginRight: 10 }}
                          />
                          <View style={{ flex: 1, minWidth: 0 }}>
                            <Text style={[styles.discOptionText, on && { color: C.brand }]} numberOfLines={1}>
                              {p.name}
                            </Text>
                            <Text style={styles.discOptionSub} numberOfLines={1}>
                              {on ? tr("pos.auto_free_on") : tr("pos.auto_free_off")}
                            </Text>
                          </View>
                          <Text style={styles.discOptionDetail}>{presetValue(p)}</Text>
                        </TouchableOpacity>
                      );
                    })}
                    {option("", tr("pos.discount_none"), null, "item-discount-none")}
                    {shown.map((p) =>
                      option(
                        p.id,
                        p.name,
                        presetValue(p),
                        `item-discount-preset-${p.id}`,
                        detailsOf(p),
                      ),
                    )}
                    {needle && shown.length === 0 && (
                      <Text style={styles.discNoMatch}>{tr("pos.discount_no_match")}</Text>
                    )}
                    {option(DISCOUNT_OTHER, tr("pos.discount_other"), null, "item-discount-other")}
                  </ScrollView>
                </View>
              )}
              {choiceId === DISCOUNT_OTHER && !pickerOpen && (
                <>
                  <View style={styles.itemRow}>
                    <Text style={styles.itemRowLabel}>{tr("pos.discount_amount")}</Text>
                    {discInputs}
                  </View>
                  <View style={styles.discReasonWrap}>
                    <Text style={styles.itemRowLabel}>{tr("pos.discount_reason")}</Text>
                    <TextInput
                      style={[styles.discReasonInput, reasonMissing && styles.discReasonInputErr]}
                      value={reason}
                      onChangeText={setReason}
                      placeholder={tr("pos.discount_reason_placeholder")}
                      placeholderTextColor={C.lineStrong}
                      multiline
                      maxLength={500}
                      testID="item-discount-reason"
                    />
                    {reasonMissing && (
                      <Text style={styles.discReasonHint}>{tr("pos.discount_reason_required")}</Text>
                    )}
                  </View>
                </>
              )}
            </>
          ) : (
            <View style={styles.itemRow}>
              <Text style={styles.itemRowLabel}>{tr("common.discount")}</Text>
              {discInputs}
            </View>
          )}

          {preset && picksFree(preset) && !pickerOpen && (
            <>
              <View style={styles.discReasonWrap}>
                <Text style={styles.itemRowLabel}>
                  {tr("pos.discount_free_pick", {
                    qty: freeQtyFor(preset, qty),
                    category: preset.free_category_name || "",
                  })}
                </Text>
              </View>
              <View style={styles.discOptions}>
                <ScrollView keyboardShouldPersistTaps="handled">
                  {preset.free_choices!.map((c) => {
                    const on = c.id === freePick;
                    return (
                      <TouchableOpacity
                        key={c.id}
                        style={[styles.discOption, on && styles.discOptionOn]}
                        onPress={() => setFreePick(c.id)}
                        testID={`item-free-pick-${c.id}`}
                      >
                        <Text
                          style={[styles.discOptionText, { flex: 1 }, on && { color: C.brand }]}
                          numberOfLines={1}
                        >
                          {c.name}
                        </Text>
                        {on && <Ionicons name="checkmark" size={18} color={C.brand} />}
                      </TouchableOpacity>
                    );
                  })}
                </ScrollView>
              </View>
            </>
          )}
          {preset && isFree(preset) && (freePick || preset.free_product) && (
            <View style={styles.itemDiscSummaryRow}>
              <Text style={styles.itemDiscSummaryText}>
                {`+ ${freeProductFor(preset, { free_pick: freePick })?.name || ""} ×${freeQtyFor(preset, qty)} ${tr("pos.discount_free")}`}
              </Text>
            </View>
          )}
          {!pickerOpen &&
            autoOn.map((p) => (
              <View key={`auto-${p.id}`} style={styles.itemDiscSummaryRow} testID={`item-auto-on-${p.id}`}>
                <Text style={styles.itemDiscSummaryText}>
                  {`+ ${p.free_product!.name} ×${freeQtyFor(p, qty)} ${tr("pos.discount_free")} ✓`}
                </Text>
              </View>
            ))}
          {discAmount > 0 && (
            <View style={styles.itemDiscSummaryRow}>
              <Text style={styles.itemDiscSummaryText}>
                −{THB(discAmount)} ({discPct.toFixed(discPct % 1 === 0 ? 0 : 1)}%)
              </Text>
            </View>
          )}

          <View style={styles.itemTotalRow}>
            <Text style={styles.itemRowLabel}>{tr("pos.line_total")}</Text>
            <Text style={styles.itemTotalVal}>{THB(lineTotal)}</Text>
          </View>

          <TouchableOpacity
            style={[styles.doneBtn, cantSave && { opacity: 0.45 }]}
            onPress={save}
            disabled={cantSave}
            testID="item-modal-save"
          >
            <Text style={styles.doneBtnText}>{tr("common.save")}</Text>
          </TouchableOpacity>
        </View>
      </KeyboardAvoidingView>
    </Modal>
  );
}

// ---------- Customer Modal ----------
// How many customers the picker pulls at a time. The book is shop-wide, so
// "all of them" is no longer a sane request: the list shows a screenful and
// the search box reaches the rest through the server.
const CUSTOMER_PAGE = 200;

function CustomerModal({
  visible,
  onClose,
  onSelect,
}: {
  visible: boolean;
  onClose: () => void;
  onSelect: (c: Customer) => void;
}) {
  useT(); // re-render this screen when the language changes
  const [customers, setCustomers] = useState<Customer[]>([]);
  // The query the page on screen was fetched for, so the local filter below
  // knows when the server has already done the filtering.
  const [loadedFor, setLoadedFor] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const [showAdd, setShowAdd] = useState(false);
  const [name, setName] = useState("");
  const [phone, setPhone] = useState("");
  const [phoneValid, setPhoneValid] = useState(true);  // true when empty or well-formed
  // Why the number was rejected, straight from PhoneInput. Kept so the save
  // button can answer "why won't this work?" instead of just refusing.
  const [phoneReason, setPhoneReason] = useState<string | undefined>();

  useEffect(() => {
    if (visible) {
      setShowAdd(false);
      setQ("");
    }
  }, [visible]);

  useEffect(() => {
    if (!visible) return;
    let live = true;
    const needle = q.trim();
    // Debounced: a cashier types a phone number a digit at a time, and every
    // keystroke would otherwise be its own round trip. Opening the picker is
    // not debounced — the first list should be there when the modal is.
    const timer = setTimeout(async () => {
      const search = needle ? `&q=${encodeURIComponent(needle)}` : "";
      const res = await apiFetch(`${API}/customers?limit=${CUSTOMER_PAGE}${search}`);
      // `null` means the body was missing or unparseable. Keep what is on
      // screen: a picker that empties itself on one bad response mid-sale is
      // worse than one showing a slightly stale list.
      const page = await safeJson<Customer[] | null>(res, null);
      if (live && page) {
        setCustomers(page);
        setLoadedFor(needle);
      }
    }, needle ? 250 : 0);
    return () => {
      live = false;
      clearTimeout(timer);
    };
  }, [visible, q]);

  const filtered = useMemo(() => {
    const needle = q.trim();
    // The page on screen was fetched for exactly this query, so the server has
    // already filtered it — on more than this side can see, since the till's
    // Customer type carries no last_name. Filtering again would drop rows the
    // server just went and found.
    if (!needle || loadedFor === needle) return customers;
    // Otherwise a request is still in flight, and this keeps the list moving
    // under the cashier's fingers. Phones are compared on `phoneMatchKey` so a
    // number typed as 0644184887 still finds one stored as +66644184887.
    const lower = needle.toLowerCase();
    const digits = phoneMatchKey(needle);
    return customers.filter((c) => {
      if (c.name.toLowerCase().includes(lower)) return true;
      if (!c.phone) return false;
      return (
        c.phone.toLowerCase().includes(lower) ||
        (!!digits && phoneMatchKey(c.phone).includes(digits))
      );
    });
  }, [customers, q, loadedFor]);

  const canSaveCustomer = !!name.trim() && phoneValid;
  // Nothing stopped a second tap from firing a second POST, and each one makes
  // its own customer row. Two rows on one phone number is now two customers
  // fighting over one loyalty account, so the repeated press this exists to
  // absorb is exactly the one that used to cause the damage. A ref, not state:
  // two taps in a frame would both read the same stale state value.
  const savingRef = useRef(false);

  const addCustomer = async () => {
    if (savingRef.current) return;
    // Claimed here rather than just before the POST: the duplicate check below
    // is a round trip now, and a second tap landing inside it would run its own
    // check, see no clash yet, and post a second row on the same number — the
    // exact thing this guard exists to stop.
    savingRef.current = true;
    try {
      await saveCustomer();
    } finally {
      savingRef.current = false;
    }
  };

  const saveCustomer = async () => {
    if (!name.trim()) {
      showAlert(tr("pos.cant_save_customer"), tr("pos.customer_needs_a_name"));
      return;
    }
    if (!phoneValid) {
      // `phoneReason` is PhoneInput's own wording — "Too long (max 9 digits)",
      // "Invalid Thailand mobile number". Nearly always the country picker
      // still sitting on Thailand under a foreign number, so say that too.
      showAlert(
        tr("pos.cant_save_customer"),
        `${phoneReason ?? tr("pos.check_the_phone_number")}\n\n${tr("pos.check_country_code")}`,
      );
      return;
    }

    // The same number on two customer rows used to be harmless — the phone was
    // a note on a card. It decides who earns the points now: the CRM keys a
    // membership on the number and never renames an existing one, so a second
    // row quietly rings up against the first row's member, under the first
    // row's name. The database holds one customer to a number now, so this is
    // the courteous half of a refusal rather than a warning: it names who has
    // the number and offers them, which is nearly always the customer the
    // cashier was about to register a second time.
    //
    // Asked of the server, not of the list on screen: that list is one page of
    // a shop-wide book, so the row already holding this number usually is not
    // in it. Compared on `phoneMatchKey` rather than as a string, because the
    // same number is stored both as E.164 and in the local form.
    const key = phoneMatchKey(phone.trim());
    let clash: Customer | undefined;
    if (key) {
      const hits = await apiFetch(
        `${API}/customers?limit=20&q=${encodeURIComponent(phone.trim())}`,
      ).then((r) => safeJson<Customer[]>(r, []));
      clash = hits.find((x) => x.phone && phoneMatchKey(x.phone) === key);
    }
    if (clash) {
      const use = await confirmDialog(
        tr("pos.number_already_used"),
        tr("pos.number_already_used_body", { name: clash.name }),
        tr("pos.use_this_customer", { name: clash.name }),
        false,
      );
      // No second row either way. Cancel leaves the form as it was, so a
      // mistyped digit — the other reason to land here — can be corrected.
      if (use) {
        setName("");
        setPhone("");
        setPhoneReason(undefined);
        setShowAdd(false);
        onSelect(clash);
      }
      return;
    }

    let c: Customer | null = null;
    try {
      const res = await apiFetch(`${API}/customers`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name.trim(), phone: phone.trim() || null }),
      });
      // The sentence, not the JSON around it: the refusal that lands here
      // ("Somchai already uses this number") is one the cashier can act on,
      // but only if they can read it.
      if (!res.ok) throw new Error(await apiErrorMessage(res));
      c = await res.json();
    } catch (e: any) {
      showAlert(tr("common.couldnt_save_customer"), e?.message || tr("pos.please_try_again"));
      return;
    }
    // Guard against a success response missing the required field — never select
    // an object the cart can't render (it reads customer.name[0]).
    if (!c || !c.name) {
      showAlert(tr("common.couldnt_save_customer"), tr("common.unexpected_response_from_server"));
      return;
    }
    setCustomers((list) => [c!, ...list]);
    setName("");
    setPhone("");
    setPhoneReason(undefined);
    setShowAdd(false);
    onSelect(c);
  };

  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={onClose}>
      <View style={styles.overlay}>
        <View style={styles.customerModal} testID="customer-modal">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={onClose}>
              <Text style={styles.cancelText}>{tr("pos.cancel")}</Text>
            </TouchableOpacity>
            <Text style={styles.modalTitle}>
              {showAdd ? tr("pos.new_customer") : tr("pos.search_customer")}
            </Text>
            <TouchableOpacity onPress={() => setShowAdd((s) => !s)} testID="toggle-add-customer">
              <Ionicons
                name={showAdd ? "close" : "create-outline"}
                size={22}
                color={C.brand}
              />
            </TouchableOpacity>
          </View>

          {showAdd ? (
            <View style={{ padding: 20, gap: 14 }}>
              <TextInput
                placeholder={tr("common.name")}
                placeholderTextColor={C.ink3}
                style={styles.textInput}
                value={name}
                onChangeText={setName}
                testID="new-cust-name"
              />
              <PhoneInput
                value={phone}
                onChange={(e164, valid, reason) => {
                  setPhone(e164);
                  setPhoneValid(valid);
                  setPhoneReason(reason);
                }}
                placeholder={tr("common.phone_optional")}
                defaultCountryCode="TH"
                testID="new-cust-phone"
              />
              <TouchableOpacity
                // Deliberately NOT `disabled`. A dimmed button that swallows
                // taps is how a cashier ends up pressing Save half a dozen
                // times at a counter and concluding the till is broken — the
                // reason it won't save is on screen, but never where they are
                // looking. It stays dimmed to signal it won't go through, and
                // says why when pressed.
                style={[styles.saveCustBtn, !canSaveCustomer && { opacity: 0.4 }]}
                onPress={addCustomer}
                testID="save-customer"
              >
                <Text style={styles.saveCustText}>{tr("pos.save_and_select")}</Text>
              </TouchableOpacity>
            </View>
          ) : (
            <>
              <View style={styles.searchBox}>
                <Ionicons name="search" size={18} color={C.ink3} />
                <TextInput
                  placeholder={tr("common.search")}
                  placeholderTextColor={C.ink3}
                  style={styles.searchInput2}
                  value={q}
                  onChangeText={setQ}
                  testID="cust-search"
                />
              </View>
              <FlatList
                data={filtered}
                keyExtractor={(i) => i.id}
                ItemSeparatorComponent={() => <View style={styles.sep} />}
                renderItem={({ item }) => (
                  <TouchableOpacity
                    style={styles.custRow}
                    onPress={() => onSelect(item)}
                    testID={`cust-${item.id}`}
                  >
                    <View style={[styles.custAvatar, { backgroundColor: item.color }]}>
                      <Text style={styles.custAvatarText}>
                        {item.name[0]?.toUpperCase() || "?"}
                      </Text>
                    </View>
                    <View style={{ flex: 1 }}>
                      <Text style={styles.custRowName} numberOfLines={1}>
                        {item.name}
                      </Text>
                      {item.phone && <Text style={styles.custRowPhone}>{item.phone}</Text>}
                      {item.last_visit && (
                        <Text style={styles.custRowLast}>
                          {tr("pos.last_visit")} {item.last_visit}
                        </Text>
                      )}
                    </View>
                  </TouchableOpacity>
                )}
                ListEmptyComponent={
                  <View style={styles.empty}>
                    <Text style={styles.emptyText}>{tr("common.no_customers")}</Text>
                  </View>
                }
              />
            </>
          )}
        </View>
      </View>
    </Modal>
  );
}

// ---------- Order Hub ----------
function OrderHubModal({ visible, onClose }: { visible: boolean; onClose: () => void }) {
  useT(); // re-render this screen when the language changes
  const [orders, setOrders] = useState<Order[]>([]);
  const [tab, setTab] = useState("all");
  const [deliveryOn, setDeliveryOn] = useState(true);
  const [expandedCol, setExpandedCol] = useState<string | null>("new");
  const { width: winW } = useWindowDimensions();
  const isNarrow = winW < 720;

  const deliveryCtrl = (
    <View style={styles.deliveryCtrl}>
      <TouchableOpacity
        style={styles.delToggle}
        onPress={() => setDeliveryOn((v) => !v)}
        testID="delivery-toggle"
      >
        <View
          style={[
            styles.delDot,
            { backgroundColor: deliveryOn ? C.brand : C.lineStrong },
          ]}
        />
        <Text style={styles.delText}>{tr("pos.delivery_on_off")}</Text>
      </TouchableOpacity>
      <TouchableOpacity style={styles.delMenu}>
        <Text style={styles.delMenuText}>{tr("pos.delivery_menu")}</Text>
      </TouchableOpacity>
    </View>
  );

  const load = async (source: string) => {
    const url = source === "all" ? `${API}/orders` : `${API}/orders?source=${source}`;
    const res = await apiFetch(url);
    const body = await res.json().catch(() => []);
    setOrders(Array.isArray(body) ? body : []);
  };

  useEffect(() => {
    if (visible) load(tab);
  }, [visible, tab]);

  const cols: { key: string; label: string; icon: any; color: string }[] = [
    { key: "new", label: tr("pos.new_order"), icon: "list-outline", color: C.warn },
    { key: "preparing", label: tr("pos.preparing"), icon: "restaurant-outline", color: "#3B82F6" },
    { key: "completed", label: tr("pos.completed"), icon: "checkmark-circle-outline", color: C.ok },
    { key: "cancel", label: tr("pos.cancel"), icon: "close-circle-outline", color: C.danger },
  ];

  const grouped = (col: string) => orders.filter((o) => o.status === col);

  const updateStatus = async (id: string, status: string) => {
    await apiFetch(`${API}/orders/${id}/status`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
    });
    load(tab);
  };

  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={onClose}>
      <View style={styles.overlay}>
        <View style={styles.orderHub} testID="order-hub-modal">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={onClose} testID="close-orderhub">
              <Ionicons name="close" size={26} color={C.ink2} />
            </TouchableOpacity>
            <Text style={styles.modalTitle}>{tr("pos.all_orders")}</Text>
            {isNarrow ? <View style={{ width: 26 }} /> : deliveryCtrl}
          </View>
          {isNarrow && (
            <View style={styles.deliveryCtrlNarrow}>{deliveryCtrl}</View>
          )}

          <View style={styles.hubTabs}>
            {["all", "counter", "delivery", "self_order", "other"].map((t) => (
              <TouchableOpacity
                key={t}
                style={[styles.hubTab, tab === t && styles.hubTabActive]}
                onPress={() => setTab(t)}
                testID={`hub-tab-${t}`}
              >
                <Text
                  style={[styles.hubTabText, tab === t && styles.hubTabTextActive]}
                >
                  {t === "self_order" ? "Self Order" : t.charAt(0).toUpperCase() + t.slice(1)}
                </Text>
              </TouchableOpacity>
            ))}
          </View>

          <View style={styles.hubSearch}>
            <Ionicons name="search" size={16} color={C.ink3} />
            <Text style={styles.hubSearchText}>{tr("pos.search_by_order_number")}</Text>
          </View>

          <ScrollView
            style={{ flex: 1 }}
            showsVerticalScrollIndicator={false}
            contentContainerStyle={[styles.kanban, isNarrow && styles.kanbanNarrow]}
          >
            {cols.map((c) => {
              const items = grouped(c.key);
              const ListContainer: any = isNarrow ? View : ScrollView;
              const listProps = isNarrow ? {} : { style: { flex: 1 } };
              const isExpanded = !isNarrow || expandedCol === c.key;
              const HeadContainer: any = isNarrow ? TouchableOpacity : View;
              const headProps = isNarrow
                ? { onPress: () => setExpandedCol((cur) => (cur === c.key ? null : c.key)), activeOpacity: 0.7 }
                : {};
              return (
                <View
                  key={c.key}
                  style={[styles.kanCol, isNarrow && styles.kanColNarrow]}
                  testID={`kan-col-${c.key}`}
                >
                  <HeadContainer style={styles.kanHead} {...headProps}>
                    <Ionicons name={c.icon} size={18} color={c.color} />
                    <Text style={styles.kanTitle}>{c.label}</Text>
                    <View style={[styles.kanCount, { backgroundColor: c.color }]}>
                      <Text style={styles.kanCountText}>{items.length}</Text>
                    </View>
                    {isNarrow && (
                      <Ionicons
                        name={isExpanded ? "chevron-up" : "chevron-down"}
                        size={18}
                        color={C.ink3}
                      />
                    )}
                  </HeadContainer>
                  {isExpanded && (
                  <ListContainer {...listProps}>
                    {items.map((o) => (
                      <TouchableOpacity
                        key={o.id}
                        style={styles.orderCard}
                        onPress={() => {
                          // simple cycle for demo
                          const next: Record<string, string> = {
                            new: "preparing",
                            preparing: "completed",
                            completed: "cancel",
                            cancel: "new",
                          };
                          updateStatus(o.id, next[o.status]);
                        }}
                        testID={`order-${o.order_number}`}
                      >
                        {o.delivery_status && (
                          <View
                            style={[
                              styles.delBadge,
                              {
                                backgroundColor:
                                  o.delivery_status === "DELIVERING"
                                    ? C.dangerTint
                                    : C.okTint,
                              },
                            ]}
                          >
                            <Text
                              style={[
                                styles.delBadgeText,
                                {
                                  color:
                                    o.delivery_status === "DELIVERING"
                                      ? C.dangerDark
                                      : C.okDark,
                                },
                              ]}
                            >
                              {o.delivery_status}
                            </Text>
                          </View>
                        )}
                        <View style={styles.orderRow}>
                          {o.delivery_provider && (
                            <View style={styles.grabPill}>
                              <Text style={styles.grabText}>{o.delivery_provider}</Text>
                            </View>
                          )}
                          <Text style={styles.orderNum}>{o.order_number}</Text>
                        </View>
                        <View style={styles.orderMeta}>
                          <View style={styles.metaItem}>
                            <Ionicons name="cube-outline" size={13} color={C.ink3} />
                            <Text style={styles.metaText}>
                              {o.items.reduce((s, i) => s + i.qty, 0)}
                            </Text>
                          </View>
                          <View style={styles.metaItem}>
                            <Text style={styles.metaText}>฿{o.total.toFixed(2)}</Text>
                          </View>
                          <View style={styles.metaItem}>
                            <Ionicons name="time-outline" size={13} color={C.ink3} />
                            <Text style={styles.metaText}>{o.created_time}</Text>
                          </View>
                        </View>
                      </TouchableOpacity>
                    ))}
                  </ListContainer>
                  )}
                </View>
              );
            })}
          </ScrollView>
        </View>
      </View>
    </Modal>
  );
}

// ---------- Parked Orders ----------
function ParkedOrdersModal({
  visible,
  onClose,
  currentCart,
  onPark,
  onRetrieve,
}: {
  visible: boolean;
  onClose: () => void;
  currentCart: CartItem[];
  onPark: () => void;
  onRetrieve: (items: CartItem[]) => void;
}) {
  useT(); // re-render this screen when the language changes
  const [parked, setParked] = useState<ParkedOrder[]>([]);

  const load = async () => {
    const res = await apiFetch(`${API}/parked-orders`);
    // safeJson, not res.json(): nothing awaits `load`, so a half-received
    // body would reject into nowhere and report as a frontend SyntaxError.
    setParked(await safeJson<ParkedOrder[]>(res, []));
  };
  useEffect(() => {
    if (visible) load();
  }, [visible]);

  // Ids with a DELETE in flight.  The buttons gave no sign that anything was
  // happening, so a cashier tapped again — and the second DELETE 404'd,
  // because the first had already removed the row.  That is REACT-NATIVE-4:
  // 291 reports across 5 cashiers, every one of them a tap that had worked.
  const deletingRef = useRef<Set<string>>(new Set());
  const [deleting, setDeleting] = useState<string[]>([]);

  const markDeleting = (id: string, on: boolean) => {
    if (on) deletingRef.current.add(id);
    else deletingRef.current.delete(id);
    setDeleting([...deletingRef.current]);
  };

  const del = async (id: string) => {
    // The ref, not `deleting` — two taps inside one frame both read the same
    // stale state and both would pass.  A ref updates synchronously, so the
    // second tap sees the first.  `disabled` below is the visible half of
    // this; it only takes effect on the next render, which is one frame too
    // late for a fast double-tap.
    if (deletingRef.current.has(id)) return;
    markDeleting(id, true);
    try {
      await apiFetch(`${API}/parked-orders/${id}`, { method: "DELETE" });
      await load();
    } finally {
      markDeleting(id, false);
    }
  };

  const retrieve = (item: ParkedOrder) => {
    // Guarded the same way: without it a double-tap loads the cart twice as
    // well as firing the second DELETE.
    if (deletingRef.current.has(item.id)) return;
    onRetrieve(item.items);
    del(item.id);
  };

  return (
    <Modal visible={visible} transparent animationType="fade" onRequestClose={onClose}>
      <View style={styles.overlay}>
        <View style={styles.parkedModal} testID="parked-modal">
          <View style={styles.modalHeader}>
            <TouchableOpacity onPress={onClose}>
              <Ionicons name="close" size={26} color={C.ink2} />
            </TouchableOpacity>
            <Text style={styles.modalTitle}>{tr("pos.save_and_retrieve")}</Text>
            <View style={{ width: 26 }} />
          </View>

          {currentCart.length > 0 && (
            <TouchableOpacity style={styles.parkBtn} onPress={onPark} testID="park-current">
              <Ionicons name="bookmark" size={18} color={C.brand} />
              <Text style={styles.parkBtnText}>{tr("pos.park_current_order")}{currentCart.length} {tr("pos.items")}</Text>
            </TouchableOpacity>
          )}

          <FlatList
            data={parked}
            keyExtractor={(i) => i.id}
            contentContainerStyle={{ padding: 16, gap: 10 }}
            ListEmptyComponent={
              <View style={styles.empty}>
                <Ionicons name="bookmarks-outline" size={40} color={C.lineStrong} />
                <Text style={styles.emptyText}>{tr("pos.no_parked_orders")}</Text>
              </View>
            }
            renderItem={({ item }) => (
              <View style={styles.parkRow} testID={`parked-${item.id}`}>
                <View style={{ flex: 1 }}>
                  <Text style={styles.parkLabel}>{item.name}</Text>
                  <Text style={styles.parkSub}>
                    {item.items.length} {tr("pos.item_s")}{" "}
                    {THB(item.items.reduce((s, i) => s + lineGross(i), 0))}
                  </Text>
                </View>
                <TouchableOpacity
                  style={styles.retrieveBtn}
                  disabled={deleting.includes(item.id)}
                  onPress={() => retrieve(item)}
                  testID={`retrieve-${item.id}`}
                >
                  <Text style={styles.retrieveBtnText}>{tr("pos.retrieve")}</Text>
                </TouchableOpacity>
                <TouchableOpacity
                  onPress={() => del(item.id)}
                  disabled={deleting.includes(item.id)}
                  testID={`park-del-${item.id}`}
                >
                  {/* Greying out is the feedback that was missing: the reason
                      the second tap happened at all was that the first left
                      the row looking untouched. */}
                  <Ionicons
                    name="trash-outline"
                    size={20}
                    color={deleting.includes(item.id) ? C.lineStrong : C.danger}
                  />
                </TouchableOpacity>
              </View>
            )}
          />
        </View>
      </View>
    </Modal>
  );
}

// ---------- Success Modal ----------
type PrintStatus =
  | null
  | { state: "printing" }
  | { state: "printed" }
  | { state: "queued"; error?: string };

function SuccessModal({
  data,
  printStatus,
  onClose,
}: {
  data: null | { order_number: string; total: number; paid: number; change: number; method: string };
  printStatus: PrintStatus;
  onClose: () => void;
}) {
  useT(); // re-render this screen when the language changes
  // The cashier already knows it worked. What they need in that second is the
  // number to count back into a hand — so change is the headline, and the word
  // "successful" is demoted to the tick.
  const hasChange = !!data && data.change > 0.005;

  return (
    <Modal visible={!!data} transparent animationType="fade" onRequestClose={onClose}>
      <View style={styles.overlay}>
        {data && (
          <View style={styles.successModal} testID="success-modal">
            <View style={styles.successIcon}>
              <Ionicons name="checkmark" size={38} color={C.ok} />
            </View>

            <Text style={styles.successTitle}>
              {hasChange ? `Give ${THB(data.change)} change` : tr("pos.paid_in_full")}
            </Text>
            <Text style={styles.successOrder}>
              {`${data.order_number} · ${methodLabel(data.method)}`}
            </Text>

            <View style={styles.successTotal}>
              <Text style={styles.successTotalLbl}>{tr("pos.bill_total_2")}</Text>
              <Money style={styles.successTotalVal} numberOfLines={1}>
                {THB(data.total)}
              </Money>
            </View>

            {/* Received/change stay available for the cashier who wants to
                check the arithmetic, just not at headline size. */}
            <View style={styles.successRow}>
              <Text style={styles.successLabel}>{tr("pos.received")}</Text>
              <Money style={styles.successVal}>{THB(data.paid)}</Money>
            </View>
            <View style={styles.successRow}>
              <Text style={styles.successLabel}>{tr("common.change")}</Text>
              <Money style={styles.successVal}>{THB(data.change)}</Money>
            </View>

            <PrintStatusPill status={printStatus} />

            <Btn
              label={tr("pos.new_sale")}
              icon="add"
              variant="blue"
              height={64}
              onPress={onClose}
              style={{ alignSelf: "stretch", marginTop: 20 }}
              textStyle={{ fontSize: 17 }}
              testID="success-done"
            />
          </View>
        )}
      </View>
    </Modal>
  );
}

function PrintStatusPill({ status }: { status: PrintStatus }) {
  useT(); // re-render this screen when the language changes
  if (!status) return null;

  if (status.state === "printing") {
    return (
      <View style={[styles.printPill, styles.printPillNeutral]} testID="print-status-printing">
        <ActivityIndicator size="small" color={C.ink2} />
        <Text style={styles.printPillText}>{tr("pos.printing_receipt")}</Text>
      </View>
    );
  }

  if (status.state === "printed") {
    return (
      <View style={[styles.printPill, styles.printPillOk]} testID="print-status-printed">
        <Ionicons name="checkmark-circle" size={16} color={C.ok} />
        <Text style={[styles.printPillText, { color: C.okDark }]}>{tr("pos.receipt_printed")}</Text>
      </View>
    );
  }

  // queued — printer unreachable; useStarPrinter has saved the job and
  // will retry every 30s until the printer comes back online.
  return (
    <View style={[styles.printPill, styles.printPillWarn]} testID="print-status-queued">
      <Ionicons name="time-outline" size={16} color={C.warnDark} />
      <View style={{ flex: 1 }}>
        <Text style={[styles.printPillText, { color: C.warnDark, fontWeight: "700" }]}>
          {tr("pos.printer_offline_receipt_queued")}
        </Text>
        <Text style={styles.printPillSub}>{tr("pos.will_print_automatically_when_the_printer")}</Text>
      </View>
    </View>
  );
}

// ---------- Drawer Modal ----------

// ============ STYLES ============

/** Workaround for React Native Web typing gap — `marginTop: "auto"` is valid CSS but not typed. */
const MARGIN_TOP_AUTO = { marginTop: "auto" as any };

const styles = StyleSheet.create({
  readOnlyWrap: { flex: 1, alignItems: "center", justifyContent: "center", padding: 24 },
  readOnlyCard: {
    maxWidth: 520, width: "100%", alignItems: "center", gap: 12, padding: 28,
    backgroundColor: C.surface, borderRadius: R.card, borderWidth: 1, borderColor: C.line,
  },
  readOnlyTitle: { fontSize: 22, fontWeight: "700", color: C.ink, textAlign: "center" },
  readOnlyBody: { fontSize: 15, lineHeight: 22, color: C.ink2, textAlign: "center" },
  readOnlyHint: { fontSize: 13, color: C.ink3, textAlign: "center" },
  root: { flex: 1, backgroundColor: C.bg },

  // ── Sale floor ─────────────────────────────────────────────────────────
  // Four zones on the tablet: rail (in the shell), category column, product
  // grid, cart. The left group and the cart are siblings so the cart keeps a
  // fixed width while the grid absorbs whatever is left.
  saleBody: { flex: 1, minHeight: 0, flexDirection: "row" },
  saleLeft: { flex: 1, minWidth: 0, padding: 16, gap: 14 },
  saleCols: { flex: 1, minHeight: 0, flexDirection: "row", gap: 14 },

  catCol: {
    width: 262,
    flexGrow: 0,
    flexShrink: 0,
    backgroundColor: C.surface,
    borderRadius: R.card,
    padding: 12,
  },
  catRow: {
    minHeight: 56,
    borderRadius: 11,
    flexDirection: "row",
    alignItems: "center",
    gap: 14,
    paddingHorizontal: 16,
    paddingVertical: 8,
  },
  catRowActive: { backgroundColor: C.brandTintSoft },
  catEmoji: { fontSize: 20, width: 24, textAlign: "center", color: C.ink2 },
  catDot: { width: 12, height: 12, borderRadius: 6, marginHorizontal: 6 },
  catRowText: { fontSize: 15, fontWeight: "600", color: C.ink2 },
  catRowTextActive: { color: C.brand, fontWeight: "700" },
  catRowSub: { fontSize: 12, color: C.ink3, marginTop: 2 },
  catCount: { fontSize: 12, color: C.ink3 },

  prodCol: {
    flex: 1,
    minWidth: 0,
    backgroundColor: C.surface,
    borderRadius: R.card,
    overflow: "hidden",
  },
  prodHead: {
    height: 64,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 22,
    gap: 12,
  },
  prodHeadTitle: {
    fontSize: 19,
    fontWeight: "700",
    color: C.ink,
    letterSpacing: -0.42,
    flexShrink: 1,
  },
  prodHeadCount: { fontSize: 13.5, color: C.ink3 },
  gridContent: { paddingHorizontal: 22, paddingTop: 4, paddingBottom: 22 },

  // Product tile
  pcard: {
    flex: 1,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 13,
    padding: 14,
    backgroundColor: C.surface,
  },
  pimg: {
    height: 118,
    borderRadius: 10,
    backgroundColor: C.sunk,
    alignItems: "center",
    justifyContent: "center",
    marginBottom: 14,
    overflow: "hidden",
  },
  pimgPhoto: { width: "100%", height: "100%" },
  pbadge: { position: "absolute", top: 22, left: 22 },
  pname: {
    fontSize: 15.5,
    fontWeight: "600",
    color: C.ink,
    letterSpacing: -0.23,
    lineHeight: 19,
  },
  pnameTh: { fontSize: 12.5, color: C.ink3, marginTop: 3 },
  pfoot: {
    marginTop: 10,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
  },
  pprice: { fontSize: 15.5, fontWeight: "700", color: C.ink2 },
  padd: {
    width: 38,
    height: 38,
    borderRadius: 10,
    backgroundColor: C.brand,
    alignItems: "center",
    justifyContent: "center",
  },

  // Action bar under the grid
  actionBar: { height: 88, flexDirection: "row", gap: 14 },
  act: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: R.card,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 12,
  },
  actText: {
    fontSize: 15,
    fontWeight: "700",
    color: C.ink2,
    letterSpacing: -0.24,
  },
  actBadge: {
    minWidth: 22,
    height: 22,
    borderRadius: 11,
    paddingHorizontal: 6,
    backgroundColor: C.brand,
    alignItems: "center",
    justifyContent: "center",
  },
  actBadgeText: { color: C.surface, fontSize: 12, fontWeight: "700" },

  // ── Cart ───────────────────────────────────────────────────────────────
  cart: {
    width: 466,
    flexGrow: 0,
    flexShrink: 0,
    backgroundColor: C.surface,
    borderLeftWidth: 1,
    borderLeftColor: C.line2,
  },
  // `flex: 1` alone is not enough here: styles.cart sets flexGrow/flexShrink to
  // 0 so the tablet column keeps its fixed width, and those longhands survive
  // the merge. The embedded sheet was therefore sized to its content, which
  // collapsed the item list to zero height — the cart looked empty even with
  // items in it. Reset the longhands explicitly.
  cartEmbedded: {
    width: "100%",
    flexGrow: 1,
    flexShrink: 1,
    flexBasis: 0,
    minHeight: 0,
    borderLeftWidth: 0,
  },
  // A floor of about two rows. Whatever else is competing for the sheet, the
  // cashier can still see what they are selling.
  cartList: { flex: 1, minHeight: 64 },
  cartHead: {
    height: 80,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 24,
    gap: 10,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  // A 601pt-tall tablet cannot spare 80pt to say "Cart" and nothing else.
  cartHeadDense: { height: 56 },
  cartTitle: {
    fontSize: 22,
    fontWeight: "800",
    color: C.ink,
    letterSpacing: -0.55,
  },
  cartCountText: { color: C.ink2Soft, fontWeight: "700" },
  clearBtn: { flexDirection: "row", alignItems: "center", gap: 8 },
  clearText: { fontSize: 15, fontWeight: "700", color: C.danger },

  crow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 14,
    paddingHorizontal: 24,
    paddingVertical: 16,
  },
  crowSep: { height: 1, marginHorizontal: 24, backgroundColor: C.line2 },
  // The CRM reward under the items: set apart by a rule above it.
  crmRewardRow: { borderTopWidth: 1, borderTopColor: C.line2, gap: 10 },
  // Phone sheet: name on its own line, controls beneath. Inline, the stepper
  // and the line total left the name about 86px on a 390px screen.
  crowStacked: { flexDirection: "column", alignItems: "stretch", gap: 10 },
  crowControls: { flexDirection: "row", alignItems: "center", gap: 12 },
  crowControlsInline: { flexDirection: "row", alignItems: "center", gap: 14 },
  crowInfo: { flex: 1, minWidth: 0 },
  crowName: {
    fontSize: 15.5,
    fontWeight: "600",
    color: C.ink,
    letterSpacing: -0.23,
  },
  crowUnit: { fontSize: 13, color: C.ink2Soft, marginTop: 4 },
  crowDisc: { fontSize: 12.5, color: C.ok, marginTop: 3 },
  crowAddOn: { fontSize: 12.5, color: C.ink2, marginTop: 2 },
  addOnSection: { paddingHorizontal: 16, paddingTop: 14 },
  addOnSectionHead: { flexDirection: "row", alignItems: "baseline", justifyContent: "space-between", marginBottom: 8 },
  addOnSectionTitle: { fontSize: 15, fontWeight: "700", color: C.ink, flexShrink: 1 },
  addOnRule: { fontSize: 12.5, color: C.ink2Soft, marginLeft: 10 },
  qty: {
    flexDirection: "row",
    alignItems: "center",
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 9,
    overflow: "hidden",
  },
  qtyBtn: {
    width: 32,
    height: 34,
    alignItems: "center",
    justifyContent: "center",
  },
  qtyText: {
    width: 44,
    height: 34,
    textAlign: "center",
    lineHeight: 34,
    fontSize: 14,
    fontWeight: "700",
    color: C.ink,
    borderLeftWidth: 1,
    borderRightWidth: 1,
    borderColor: C.line,
  },
  crowLine: {
    width: 84,
    textAlign: "right",
    fontSize: 15.5,
    fontWeight: "700",
    color: C.ink,
  },
  crowRm: { width: 22, alignItems: "center" },
  // An automatic free line's quantity: as wide as the −/+ pill (buttons
  // 32 + 44 + 32, plus its border) so the column lines up, with no buttons.
  qtyAuto: { width: 110, alignItems: "center" },
  qtyTextAuto: { borderLeftWidth: 0, borderRightWidth: 0 },

  totals: {
    paddingHorizontal: 24,
    paddingTop: 20,
    borderTopWidth: 1,
    borderTopColor: C.line2,
  },
  tr: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingVertical: 6,
  },
  totalsDense: { paddingTop: 10 },
  trDense: { paddingVertical: 2 },
  trLabel: { fontSize: 15, color: C.ink2Soft },
  trValue: { fontSize: 15, fontWeight: "600", color: C.ink2 },
  dash: {
    borderTopWidth: 1,
    borderTopColor: C.line,
    borderStyle: "dashed",
    marginVertical: 14,
  },
  trBig: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "baseline",
    paddingBottom: 4,
  },
  trBigLabel: {
    fontSize: 20,
    fontWeight: "800",
    color: C.ink,
    letterSpacing: -0.5,
  },
  trBigValue: {
    fontSize: 30,
    fontWeight: "800",
    color: C.brand,
    letterSpacing: -1.05,
  },
  checkout: {
    margin: 20,
    marginTop: 16,
    height: 72,
    borderRadius: R.card,
    backgroundColor: C.brand,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 26,
    gap: 16,
  },
  checkoutOff: { backgroundColor: C.lineStrong },
  // The one control that must never be the thing pushed off the bottom.
  checkoutDense: { height: 56, margin: 12, marginTop: 10, paddingHorizontal: 18 },
  checkoutText: {
    fontSize: 19,
    fontWeight: "700",
    color: C.surface,
    letterSpacing: -0.38,
  },
  checkoutAmt: { fontSize: 21, fontWeight: "800", color: C.surface },

  // ── Top-bar status cluster ─────────────────────────────────────────────
  statusPill: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    height: 36,
    paddingHorizontal: 14,
    borderRadius: R.pill,
    backgroundColor: C.warnTint,
  },
  statusText: { fontSize: 13.5, fontWeight: "700" },
  statusDot: {
    width: 8,
    height: 8,
    borderRadius: 4,
    backgroundColor: C.ok,
  },
  topClock: {
    fontSize: 20,
    fontWeight: "600",
    color: C.ink2,
    letterSpacing: -0.5,
  },

  // ── Checkout modal ─────────────────────────────────────────────────────
  payModal: {
    width: "94%",
    maxWidth: 1000,
    height: "90%",
    maxHeight: 800,
    backgroundColor: C.surface,
    borderRadius: R.modal,
    overflow: "hidden",
  },
  payModalNarrow: { width: "100%", height: "100%", maxHeight: "100%", borderRadius: 0 },
  payHead: {
    height: 76,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 26,
    gap: 14,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  payHeadTitle: {
    fontSize: 21,
    fontWeight: "800",
    color: C.ink,
    letterSpacing: -0.53,
  },
  xbtn: {
    width: 40,
    height: 40,
    borderRadius: 11,
    borderWidth: 1,
    borderColor: C.line,
    alignItems: "center",
    justifyContent: "center",
  },
  paySplit: { flex: 1, minHeight: 0, flexDirection: "row" },

  payLeftWrap: {
    width: 274,
    flexGrow: 0,
    flexShrink: 0,
    borderRightWidth: 1,
    borderRightColor: C.line2,
  },
  payLeft: { padding: 18, gap: 10, flexGrow: 1 },
  payLeftNarrow: {
    maxHeight: 88,
    flexGrow: 0,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  payLeftNarrowInner: { padding: 14, gap: 10, alignItems: "center" },
  pm: {
    height: 68,
    borderRadius: 13,
    borderWidth: 1,
    borderColor: C.line,
    flexDirection: "row",
    alignItems: "center",
    gap: 14,
    paddingHorizontal: 16,
  },
  pmNarrow: { height: 60, paddingHorizontal: 14 },
  pmOn: {
    borderWidth: 2,
    borderColor: C.brand,
    backgroundColor: C.brandTintSoft,
    paddingHorizontal: 15,
  },
  pmIcon: {
    width: 40,
    height: 40,
    borderRadius: 11,
    alignItems: "center",
    justifyContent: "center",
  },
  pmText: { fontSize: 16, fontWeight: "700", color: C.ink2 },
  pmTextOn: { color: C.brand },
  payNote: {
    marginTop: "auto",
    padding: 16,
    borderRadius: 13,
    backgroundColor: C.sunk,
  },
  payNoteText: { fontSize: 13.5, color: C.ink2Soft, lineHeight: 21 },

  payRight: { flex: 1, minWidth: 0 },
  due: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "space-between",
    gap: 12,
    marginHorizontal: 28,
    paddingTop: 22,
    paddingBottom: 18,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  dueLabel: {
    ...MONO,
    fontSize: 10,
    letterSpacing: 1.3,
    color: C.ink2Soft,
  },
  dueVal: {
    fontSize: 38,
    fontWeight: "800",
    color: C.brand,
    letterSpacing: -1.4,
    flexShrink: 1,
  },
  payPane: { padding: 24, paddingTop: 18, flexGrow: 1 },

  cashPane: { flex: 1 },
  paneLbl: {
    ...MONO,
    fontSize: 10,
    letterSpacing: 1.3,
    color: C.ink2Soft,
    marginBottom: 12,
  },
  quickGrid: { flexDirection: "row", flexWrap: "wrap", gap: 10 },
  qk: {
    flexGrow: 1,
    flexBasis: "22%",
    height: 60,
    borderRadius: R.control,
    borderWidth: 1,
    borderColor: C.line,
    backgroundColor: C.surface,
    alignItems: "center",
    justifyContent: "center",
  },
  qkOn: { backgroundColor: C.brand, borderColor: C.brand },
  qkText: { fontSize: 16, fontWeight: "700", color: C.ink2 },
  qkTextOn: { color: C.surface },

  padWrap: { marginTop: 16, gap: 10 },
  padDisplay: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "flex-end",
    gap: 10,
    paddingHorizontal: 18,
    paddingVertical: 14,
    borderRadius: R.control,
    backgroundColor: C.sunk,
  },
  padDisplayLbl: { fontSize: 13, fontWeight: "700", color: C.ink3 },
  padDisplayVal: { fontSize: 28, fontWeight: "700", color: C.ink, letterSpacing: -0.9 },
  padClear: {
    height: 44,
    borderRadius: R.control,
    borderWidth: 1,
    borderColor: C.line,
    alignItems: "center",
    justifyContent: "center",
  },
  padClearText: { fontSize: 14, fontWeight: "700", color: C.ink2Soft },

  tender: {
    marginTop: 18,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 13,
    backgroundColor: C.sunk,
    paddingHorizontal: 20,
    paddingVertical: 18,
    gap: 12,
  },
  tenderRow: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "space-between",
    gap: 12,
  },
  tenderLbl: { fontSize: 15.5, color: C.ink2Soft },
  tenderVal: { fontSize: 18, fontWeight: "700", color: C.ink },
  tenderValSoft: { fontSize: 15.5, color: C.ink2 },
  tenderChange: {
    borderTopWidth: 1,
    borderTopColor: C.line,
    paddingTop: 14,
  },
  tenderChangeLbl: { fontSize: 16, fontWeight: "700", color: C.ok },
  tenderChangeVal: {
    fontSize: 32,
    fontWeight: "800",
    color: C.ok,
    letterSpacing: -1.1,
    flexShrink: 1,
  },

  cashFixed: {
    flex: 1,
    minHeight: 0,
    paddingHorizontal: 24,
    paddingTop: 10,
    paddingBottom: 4,
  },
  padScroll: { marginTop: 10, flex: 1, minHeight: 0 },
  payFoot: {
    flexDirection: "row",
    gap: 12,
    padding: 20,
    borderTopWidth: 1,
    borderTopColor: C.line2,
  },

  // ── Shift gate ─────────────────────────────────────────────────────────
  shiftGateCard: {
    width: "100%",
    maxWidth: 420,
    backgroundColor: C.surface,
    borderRadius: R.modal,
    padding: 32,
    alignItems: "center",
  },
  shiftGateIcon: {
    width: 64,
    height: 64,
    borderRadius: 32,
    backgroundColor: C.brandTintSoft,
    alignItems: "center",
    justifyContent: "center",
    marginBottom: 20,
  },
  shiftGateNote: {
    fontSize: 14.5,
    color: C.ink2Soft,
    textAlign: "center",
    lineHeight: 21,
    marginTop: 8,
  },

  // Top bar
  topBar: {
    height: 60,
    backgroundColor: C.surface,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 12,
    gap: 8,
    borderBottomWidth: 1,
    borderBottomColor: C.line,
  },
  menuBtn: { width: 40, height: 40, alignItems: "center", justifyContent: "center" },
  topBrand: { flexDirection: "row", alignItems: "center", gap: 9, marginRight: 4 },
  topBrandLogo: { width: 36, height: 36, borderRadius: 10 },
  topBrandName: { fontSize: 14, fontWeight: "800", color: C.ink, letterSpacing: -0.2 },
  searchWrap: {
    flex: 1,
    height: 40,
    backgroundColor: C.bg,
    borderRadius: 10,
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 12,
    gap: 8,
    maxWidth: 360,
  },
  searchInput: { flex: 1, fontSize: 14, color: C.ink, ...(Platform.OS === "web" ? { outlineStyle: "none" as any } : {}) },
  tbItem: { alignItems: "center", paddingHorizontal: 12, minWidth: 64 },
  tbItemCompact: { minWidth: 40, paddingHorizontal: 6 },
  tbLabel: { fontSize: 10, color: C.ink2, marginTop: 2, fontWeight: "500" },
  badge: {
    position: "absolute",
    top: -4,
    right: -8,
    backgroundColor: C.brand,
    minWidth: 16,
    height: 16,
    borderRadius: 8,
    paddingHorizontal: 4,
    alignItems: "center",
    justifyContent: "center",
  },
  badgeText: { color: C.surface, fontSize: 10, fontWeight: "700" },
  staffChip: {
    flexDirection: "row",
    alignItems: "center",
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 20,
    backgroundColor: C.brandTint,
  },
  staffText: { fontSize: 12, color: C.brand, fontWeight: "600" },
  branchChip: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    paddingHorizontal: 10,
    paddingVertical: 6,
    borderRadius: 20,
    borderWidth: 1,
    borderColor: C.line,
    backgroundColor: C.surface,
    maxWidth: 200,
  },
  branchChipText: { fontSize: 12, color: C.ink, fontWeight: "600" },
  mobileTopRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    paddingHorizontal: 12,
    paddingTop: 8,
  },
  branchChipMobile: {
    flexDirection: "row",
    alignItems: "center",
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 8,
    borderRadius: 999,
    borderWidth: 1,
    borderColor: C.line,
    backgroundColor: C.surface,
    maxWidth: 130,
  },
  branchChipMobileText: { fontSize: 12, color: C.ink, fontWeight: "600" },
  adminBtn: {
    flexDirection: "row",
    alignItems: "center",
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 6,
    borderRadius: 8,
    borderWidth: 1,
    borderColor: C.brand,
  },
  adminBtnText: { fontSize: 12, fontWeight: "700", color: C.brand },
  logoutBtn: { padding: 8 },

  // Main
  main: { flex: 1, flexDirection: "row" },
  mainStacked: { flexDirection: "column" },

  // Mobile search
  mobileSearchWrap: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    margin: 12,
    marginBottom: 0,
    height: 44,
    backgroundColor: C.surface,
    borderRadius: 10,
    paddingHorizontal: 14,
    borderWidth: 1,
    borderColor: C.line,
  },

  // Horizontal category strip — sits above the grid at every width now that
  // the vertical rail is gone.
  catStrip: {
    maxHeight: 62,
    paddingVertical: 12,
    flexGrow: 0,
  },
  // Upsell strip. Same "horizontal rail in the product column" shape as
  // catStrip above, one line taller to carry the reason.
  sugWrap: { paddingTop: 10, paddingBottom: 2 },
  sugHead: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    paddingHorizontal: 22,
    marginBottom: 7,
  },
  sugHeadText: {
    fontSize: 12.5,
    fontWeight: "600",
    color: C.ink2Soft,
    letterSpacing: -0.1,
    flexShrink: 1,
  },
  sugStrip: { maxHeight: 60, flexGrow: 0 },
  sugChip: {
    height: 52,
    flexDirection: "row",
    alignItems: "center",
    gap: 9,
    paddingLeft: 8,
    paddingRight: 12,
    borderRadius: 12,
    backgroundColor: C.brandTintSoft,
    borderWidth: 1,
    borderColor: C.brandTint,
    maxWidth: 210,
  },
  sugThumb: {
    width: 36,
    height: 36,
    borderRadius: 8,
    backgroundColor: C.surface,
    alignItems: "center",
    justifyContent: "center",
    overflow: "hidden",
  },
  sugThumbPhoto: { width: "100%", height: "100%" },
  sugName: { fontSize: 13.5, fontWeight: "600", color: C.ink, letterSpacing: -0.15 },
  sugPrice: { fontSize: 12, color: C.ink2Soft, marginTop: 1 },

  catChip: {
    height: 38,
    paddingHorizontal: 16,
    borderRadius: 10,
    backgroundColor: C.surface,
    borderWidth: 1,
    borderColor: C.line,
    alignItems: "center",
    justifyContent: "center",
    minWidth: 72,
  },
  catChipActive: { backgroundColor: C.brand, borderColor: C.brand },
  freePickCats: { gap: 8, paddingHorizontal: 16, paddingBottom: 10 },
  catChipText: { fontSize: 14, fontWeight: "600", color: C.ink2 },
  catChipTextActive: { color: C.surface, fontWeight: "700" },

  // FAB cart (mobile)
  fabCart: {
    position: "absolute",
    left: 12,
    right: 12,
    bottom: 12,
    flexDirection: "row",
    alignItems: "center",
    backgroundColor: C.brand,
    borderRadius: 14,
    paddingHorizontal: 18,
    paddingVertical: 14,
    gap: 14,
    shadowColor: "#0B2050",
    shadowOffset: { width: 0, height: 6 },
    shadowOpacity: 0.28,
    shadowRadius: 16,
    elevation: 8,
  },
  fabLeft: { flexDirection: "row", alignItems: "center" },
  fabBadge: {
    marginLeft: -8,
    marginTop: -10,
    minWidth: 20,
    height: 20,
    borderRadius: 10,
    backgroundColor: C.surface,
    paddingHorizontal: 6,
    alignItems: "center",
    justifyContent: "center",
  },
  fabBadgeText: { color: C.brand, fontSize: 11, fontWeight: "700" },
  fabMid: { flex: 1, minWidth: 0 },
  fabCust: { flexDirection: "row", alignItems: "center", gap: 4 },
  fabCustName: {
    color: "rgba(255,255,255,0.92)",
    fontSize: 11,
    fontWeight: "700",
    flexShrink: 1,
  },
  fabTotalLabel: { color: "rgba(255,255,255,0.75)", fontSize: 11, fontWeight: "600" },
  fabTotal: { ...MONO, color: C.surface, fontSize: 19, fontWeight: "800" },
  fabRight: { flexDirection: "row", alignItems: "center", gap: 4 },
  fabView: { color: C.surface, fontSize: 14, fontWeight: "700" },

  // Mobile cart bottom sheet
  cartSheetOverlay: { flex: 1, backgroundColor: C.scrim, justifyContent: "flex-end" },
  cartSheet: {
    flex: 1,
    backgroundColor: C.surface,
    borderTopLeftRadius: 24,
    borderTopRightRadius: 24,
    paddingTop: 10,
    maxHeight: "85%",
  },
  cartSheetHandle: {
    width: 40,
    height: 4,
    borderRadius: 2,
    backgroundColor: C.lineStrong,
    alignSelf: "center",
    marginBottom: 8,
  },
  cartSheetHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    paddingHorizontal: 24,
    paddingBottom: 14,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  cartSheetTitle: { fontSize: 20, fontWeight: "800", color: C.ink, letterSpacing: -0.5 },
  mobileDiscBtn: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 6,
    marginHorizontal: 14,
    marginTop: 8,
    paddingVertical: 10,
    borderRadius: 10,
    borderWidth: 1,
    borderColor: C.brand,
  },
  mobileDiscText: { color: C.brand, fontSize: 13, fontWeight: "600" },

  // Center
  center: { flex: 1 },
  productCard: {
    flex: 1,
    height: 168,
    backgroundColor: C.ink,
    borderRadius: 16,
    overflow: "hidden",
    maxWidth: "24%",
    shadowColor: "#000",
    shadowOffset: { width: 0, height: 2 },
    shadowOpacity: 0.12,
    shadowRadius: 8,
    elevation: 3,
  },
  productImg: {
    position: "absolute",
    top: 0, left: 0, right: 0, bottom: 0,
    width: "100%", height: "100%",
    backgroundColor: C.ink,
  },
  productNoImg: {
    position: "absolute",
    top: 0, left: 0, right: 0, bottom: 0,
    alignItems: "center",
    justifyContent: "center",
  },
  priceTag: {
    position: "absolute",
    top: 8,
    right: 8,
    backgroundColor: C.brand,
    paddingHorizontal: 9,
    paddingVertical: 4,
    borderRadius: 9,
  },
  priceTagText: { fontSize: 12, fontWeight: "800", color: C.surface },
  productFooter: {
    position: "absolute",
    left: 0,
    right: 0,
    bottom: 0,
    paddingHorizontal: 10,
    paddingTop: 14,
    paddingBottom: 10,
    backgroundColor: "rgba(20,20,22,0.62)",
  },
  productName: { fontSize: 13, fontWeight: "700", color: C.surface, lineHeight: 17 },
  empty: { flex: 1, alignItems: "center", justifyContent: "center", padding: 40, gap: 10 },
  emptyText: { color: C.ink3, fontSize: 14 },

  // Order panel (left column on tablet, sheet body on phone)
  orderPanel: {
    width: 330,
    backgroundColor: C.surface,
    borderRightWidth: 1,
    borderRightColor: C.line,
    padding: 14,
    flexDirection: "column",
  },
  orderPanelEmbedded: {
    flex: 1,
    width: "100%",
    borderRightWidth: 0,
  },
  cartHeader: { alignItems: "center", marginBottom: 8 },
  custChip: {
    flexDirection: "row",
    alignItems: "center",
    gap: 10,
    backgroundColor: C.brandTintSoft,
    marginHorizontal: 24,
    marginTop: 14,
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: 11,
  },
  // Shown in place of the chip while the bill has no member on it.
  custAdd: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    marginHorizontal: 24,
    marginTop: 14,
    paddingVertical: 11,
    borderRadius: 11,
    borderWidth: 1,
    borderStyle: "dashed",
    borderColor: C.brand,
    backgroundColor: C.brandTintSoft,
  },
  custAddText: { fontSize: 13.5, fontWeight: "700", color: C.brand },
  custDot: {
    width: 28,
    height: 28,
    borderRadius: 14,
    alignItems: "center",
    justifyContent: "center",
  },
  custInitial: { color: C.surface, fontWeight: "700", fontSize: 12 },
  custName: { flex: 1, fontSize: 14, fontWeight: "600", color: C.ink },

  // Loyalty sits directly under the customer chip and reads as part of it —
  // same margins, no border of its own, so the two are one block about this
  // customer rather than a chip and an unrelated card below it.
  loyaltyBox: {
    flexDirection: "row",
    flexWrap: "wrap",
    alignItems: "center",
    gap: 8,
    marginHorizontal: 24,
    marginTop: 6,
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderRadius: 11,
    backgroundColor: C.sunk,
    // The cart is a fixed-height column on the phone sheet. Without these the
    // box holds its full content size and the item list underneath is the only
    // thing that gives, so the sale you are ringing up disappears behind a list
    // of vouchers. Let the box shrink; the reward list inside it scrolls.
    flexShrink: 1,
    minHeight: 0,
  },
  // The loading and error states are a single icon-and-text line, which is what
  // the wrapping row above is for. The list state is genuinely a column, and it
  // has to say so: on a row, flexShrink governs width, so the reward list could
  // not give height back no matter what it was allowed to do, and it painted
  // straight over the cart underneath.
  loyaltyBoxCol: {
    flexDirection: "column",
    // Inherited `wrap` is not harmless here: once this is a bounded column,
    // wrapping moves the overflow into a second column off the side of the
    // screen instead of down, and the reward list simply disappears.
    flexWrap: "nowrap",
    alignItems: "stretch",
    gap: 6,
    overflow: "hidden",
  },
  loyaltyHead: { flexDirection: "row", alignItems: "center", gap: 6, width: "100%" },
  // Reads as a link under the points line rather than as a button competing
  // with Checkout. alignSelf keeps the tap target to the words themselves —
  // full width here would sit directly above the rewards and get hit by a
  // thumb aiming for the first one.
  loyaltyViewerRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    alignSelf: "flex-start",
    paddingVertical: 3,
    minHeight: 24,
  },
  // A fixed box for the icon so the spinner that replaces it — taller and
  // wider than a 14pt glyph — does not shunt the label sideways mid-tap.
  loyaltyViewerIcon: { width: 16, alignItems: "center", justifyContent: "center" },
  loyaltyViewerText: { fontSize: 12, fontWeight: "700", color: C.brand },
  loyaltyPoints: { ...MONO, fontSize: 13, fontWeight: "700", color: C.ink },
  loyaltyTier: { flex: 1, fontSize: 12, color: C.ink2Soft },
  loyaltyMuted: { fontSize: 12, color: C.ink2Soft },
  loyaltyRetry: { fontSize: 12, fontWeight: "700", color: C.brand },
  loyaltyToggleRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    width: "100%",
    paddingVertical: 2,
  },
  loyaltyRewardsLabel: { fontSize: 12, fontWeight: "600", color: C.ink2 },
  // Roughly four rows. Enough that a short list never scrolls, low enough that
  // the item list and the Checkout button always keep their share of the sheet.
  loyaltyRewardList: { width: "100%", maxHeight: 176, flexShrink: 1, minHeight: 0 },
  loyaltyRewardListInner: { paddingBottom: 2 },
  // Unbounded: the cart's own list is the scroller in this arrangement.
  loyaltyRewardListFlat: { width: "100%" },
  loyaltyReadyPill: {
    backgroundColor: C.okTint,
    borderRadius: R.pill,
    paddingHorizontal: 8,
    paddingVertical: 2,
  },
  loyaltyReadyText: { fontSize: 10, fontWeight: "700", color: C.okDark },
  rewardRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    width: "100%",
    paddingVertical: 6,
    paddingLeft: 4,
  },
  // Held vouchers are the customer's to spend, not the cashier's, and the
  // dimming is what says so before anyone reaches for a control that isn't there.
  rewardRowHeld: { opacity: 0.6 },
  // Dimmed, never hidden and never truly disabled: the row still has to be
  // tappable, because the tap is what explains the minimum.
  rewardRowBlocked: { opacity: 0.55 },
  rewardNoteBlocked: { color: C.warn, fontWeight: "600" },
  rewardTitle: { fontSize: 13, fontWeight: "600", color: C.ink },
  rewardTitleHeld: { fontSize: 13, fontWeight: "500", color: C.ink2 },
  rewardNote: { fontSize: 11, color: C.ink2Soft, marginTop: 1 },

  totalBox: {
    backgroundColor: C.surface,
    paddingVertical: 14,
    marginBottom: 10,
  },
  sumTotalRow: { flexDirection: "row", justifyContent: "space-between", alignItems: "center", marginBottom: 4 },
  totalLabel: { fontSize: 13, color: C.ink2, fontWeight: "500" },
  subTotalVal: { fontSize: 14, color: C.ink, fontWeight: "600" },
  discRow: { flexDirection: "row", justifyContent: "space-between", marginTop: 6 },
  discLabel: { fontSize: 11, color: C.danger },
  discVal: { fontSize: 12, color: C.danger, fontWeight: "600" },
  totalRow: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "space-between",
    marginTop: 8,
    paddingTop: 10,
    borderTopWidth: 1,
    borderTopColor: C.line,
  },
  thbText: { fontSize: 14, color: C.ink3, fontWeight: "600" },
  totalVal: { fontSize: 36, fontWeight: "300", color: C.ink, letterSpacing: -1 },
  payBtn: {
    backgroundColor: C.brand,
    height: 56,
    borderRadius: 12,
    alignItems: "center",
    justifyContent: "center",
    marginBottom: 14,
  },
  payBtnDisabled: { backgroundColor: C.lineStrong },
  payBtnText: { color: C.surface, fontSize: 18, fontWeight: "700" },
  cartListHeader: {
    flexDirection: "row",
    justifyContent: "flex-end",
    marginBottom: 8,
  },
  cartListCount: { fontSize: 11, color: C.ink3 },
  cartFooterRow: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "flex-end",
    paddingVertical: 10,
    paddingHorizontal: 6,
    borderTopWidth: 1,
    borderTopColor: C.line,
    marginTop: 6,
  },
  footerTrash: {
    width: 34,
    height: 34,
    borderRadius: 8,
    backgroundColor: C.dangerTint,
    alignItems: "center",
    justifyContent: "center",
  },
  cartItem: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    paddingVertical: 10,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  cartItemName: { fontSize: 12, color: C.ink, fontWeight: "600" },
  cartItemPrice: { fontSize: 11, color: C.ink3, marginTop: 2 },
  // (The old cart-row styles lived here; the cart now uses the crow/qty/
  //  totals set defined at the top of this sheet.)

  // Generic modal
  overlay: {
    flex: 1,
    backgroundColor: C.scrim,
    alignItems: "center",
    justifyContent: "center",
    padding: 20,
  },
  modalHeader: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    padding: 16,
    borderBottomWidth: 1,
    borderBottomColor: C.line,
  },
  modalTitle: { fontSize: 17, fontWeight: "700", color: C.ink, flex: 1, textAlign: "center", marginHorizontal: 8 },

  // Cart item edit modal (per-line qty + discount)
  itemModal: { width: "100%", maxWidth: 440, backgroundColor: C.surface, borderRadius: 16, overflow: "hidden" },
  itemRow: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    paddingHorizontal: 20,
    paddingVertical: 16,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  itemRowLabel: { fontSize: 15, color: C.ink, fontWeight: "600" },
  itemStepper: { flexDirection: "row", alignItems: "center", gap: 18 },
  itemStepBtn: {
    width: 38,
    height: 38,
    borderRadius: 10,
    borderWidth: 1,
    borderColor: C.line,
    alignItems: "center",
    justifyContent: "center",
  },
  itemStepVal: { fontSize: 18, fontWeight: "700", minWidth: 28, textAlign: "center", color: C.ink },
  itemDiscControls: { flexDirection: "row", alignItems: "center", gap: 10 },
  discModeToggle: {
    flexDirection: "row",
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    overflow: "hidden",
  },
  discModeBtn: {
    width: 38,
    height: 38,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: C.surface,
  },
  discModeBtnActive: { backgroundColor: C.brand },
  discModeText: { fontSize: 16, fontWeight: "700", color: C.ink2Soft },
  discModeTextActive: { color: C.surface },
  itemDiscInput: {
    minWidth: 90,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 8,
    fontSize: 16,
    fontWeight: "700",
    color: C.danger,
    textAlign: "right",
  },
  itemDiscSummaryRow: {
    paddingHorizontal: 20,
    paddingBottom: 12,
    marginTop: -4,
    alignItems: "flex-end",
  },
  itemDiscSummaryText: { fontSize: 13, fontWeight: "700", color: C.danger },
  itemTotalRow: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
    paddingHorizontal: 20,
    paddingVertical: 16,
  },
  itemTotalVal: { fontSize: 18, fontWeight: "800", color: C.brand },
  cartItemDisc: { fontSize: 11, color: C.danger, marginTop: 2, fontWeight: "600" },
  // Discount-preset dropdown (branches with discount types switched on)
  discSelect: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    minWidth: 180,
    maxWidth: 240,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 9,
  },
  discSelectOpen: { borderColor: C.brand },
  discSelectText: { flex: 1, fontSize: 15, fontWeight: "600", color: C.ink },
  discOptions: {
    maxHeight: 320,
    marginHorizontal: 20,
    marginBottom: 8,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    overflow: "hidden",
  },
  discOption: {
    flexDirection: "row",
    alignItems: "center",
    paddingHorizontal: 14,
    paddingVertical: 12,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  discOptionOn: { backgroundColor: C.bg },
  discSearch: { margin: 8 },
  discNoMatch: {
    paddingHorizontal: 14,
    paddingVertical: 12,
    fontSize: 14,
    color: C.ink3,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  discOptionText: { fontSize: 15, fontWeight: "600", color: C.ink },
  discOptionDetail: { fontSize: 14, fontWeight: "700", color: C.danger },
  discOptionSub: { fontSize: 12, color: C.ink3, marginTop: 2 },
  discChosenDetails: { paddingHorizontal: 20, paddingTop: 0, paddingBottom: 10, marginTop: -8 },
  discReasonWrap: {
    paddingHorizontal: 20,
    paddingVertical: 12,
    gap: 8,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  discReasonInput: {
    minHeight: 64,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    paddingHorizontal: 12,
    paddingVertical: 8,
    fontSize: 15,
    color: C.ink,
    textAlignVertical: "top",
  },
  discReasonInputErr: { borderColor: C.danger },
  discReasonHint: { fontSize: 12.5, color: C.danger, fontWeight: "600" },

  // Payment modal
  paymentModal: {
    width: "92%",
    maxWidth: 1000,
    height: "88%",
    backgroundColor: C.surface,
    borderRadius: 20,
    overflow: "hidden",
  },
  paymentBody: { flex: 1, flexDirection: "row", padding: 16, gap: 16 },
  methodsCol: { width: 140, gap: 10 },
  methodsColNarrow: {
    width: "100%",
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 8,
  },
  methodBtn: {
    padding: 14,
    borderRadius: 12,
    borderWidth: 2,
    borderColor: C.line,
    alignItems: "center",
    gap: 6,
    minWidth: 100,
    flexGrow: 1,
    flexBasis: 100,
  },
  methodBtnActive: { borderColor: C.brand, backgroundColor: C.brandTint },
  methodText: { fontSize: 12, fontWeight: "600", color: C.ink2 },
  methodTextActive: { color: C.brand },

  padCol: { flex: 1, gap: 10 },
  amountDisplay: {
    backgroundColor: C.bg,
    borderRadius: 12,
    padding: 18,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "space-between",
  },
  thbSmall: { fontSize: 14, color: C.ink3, fontWeight: "600" },
  amountText: { fontSize: 32, fontWeight: "700", color: C.ink },

  // Numpad + quick amounts side-by-side layout
  padWithQuicks: {
    flex: 1,
    flexDirection: "row",
    gap: 8,
  },
  padGridWrap: {
    flex: 1,
    gap: 8,
  },
  padGrid: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 8,
  },
  padBtn: {
    // Four across — 0-9, a decimal point and backspace fit one clean block.
    flexGrow: 1,
    flexBasis: "22%",
    height: 56,
    backgroundColor: C.sunk,
    borderRadius: R.control,
    alignItems: "center",
    justifyContent: "center",
  },
  padText: { fontSize: 22, fontWeight: "600", color: C.ink },

  // Bottom row: Clear + Backspace side-by-side
  padBottomRow: {
    flexDirection: "row",
    gap: 8,
  },
  clearPadBtnHalf: {
    flex: 1,
    backgroundColor: C.warnTint,
    borderRadius: 12,
    paddingVertical: 10,
    alignItems: "center",
    justifyContent: "center",
  },
  backspacePadBtn: {
    flex: 1,
    backgroundColor: C.dangerTint,
    borderRadius: 12,
    paddingVertical: 10,
    alignItems: "center",
    justifyContent: "center",
  },
  clearPadBtn: {
    backgroundColor: C.warnTint,
    padding: 12,
    borderRadius: 12,
    alignItems: "center",
  },
  clearPadText: { fontSize: 16, fontWeight: "700", color: C.warnDark },

  // Quick amounts as a vertical column beside numpad
  quickColInline: {
    width: 64,
    gap: 8,
    justifyContent: "flex-start",
  },
  quickBtnInline: {
    backgroundColor: C.bgSoft,
    borderRadius: 12,
    alignItems: "center",
    justifyContent: "center",
    paddingVertical: 12,
  },
  quickTextInline: { fontSize: 14, fontWeight: "700", color: C.brand },
  // Quick-amount chips shown horizontally above the keypad on phone, so the
  // numpad gets the full width instead of fighting with a side column.
  quickRowMobile: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 6,
  },
  quickChipMobile: {
    backgroundColor: C.brandTint,
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: 999,
  },
  quickChipMobileText: { fontSize: 13, fontWeight: "700", color: C.brand },

  quickCol: { width: 168, minWidth: 168, gap: 12 },
  netBox: {
    backgroundColor: C.bg,
    borderRadius: 12,
    padding: 12,
    alignItems: "center",
  },
  netLabel: { fontSize: 11, color: C.ink2, fontWeight: "600" },
  netHint: { fontSize: 9, color: C.ink3, marginTop: 2 },
  netVal: { fontSize: 16, color: C.brand, fontWeight: "700", marginTop: 6 },
  quickBtn: {
    backgroundColor: C.bgSoft,
    borderRadius: 10,
    padding: 14,
    alignItems: "center",
  },
  quickText: { fontSize: 16, fontWeight: "700", color: C.ink },

  // QR pane (Thai QR / KBank)
  qrPane: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 14,
    borderWidth: 1,
    borderColor: C.line,
    padding: 16,
    alignItems: "center",
    gap: 10,
  },
  qrHeader: {
    backgroundColor: "#1E3A8A",
    paddingVertical: 12,
    paddingHorizontal: 20,
    borderRadius: 8,
    alignSelf: "stretch",
    alignItems: "center",
  },
  qrHeaderText: { color: C.surface, fontSize: 16, fontWeight: "700" },
  qrBrandRow: { flexDirection: "row", gap: 10, flexWrap: "wrap", justifyContent: "center" },
  brandPill: {
    paddingHorizontal: 10,
    paddingVertical: 4,
    backgroundColor: C.bg,
    borderRadius: 4,
    fontSize: 11,
    color: C.ink2,
    fontWeight: "700",
  },
  qrHint: { fontSize: 11, color: C.ink2, textAlign: "center" },
  qrBy: { fontSize: 11, color: C.ink3 },
  qrBox: {
    width: 160,
    height: 160,
    alignItems: "center",
    justifyContent: "center",
    backgroundColor: C.surface,
    borderWidth: 2,
    borderColor: C.brand,
    borderRadius: 10,
  },
  qrAmount: { fontSize: 22, fontWeight: "700", color: C.brand },
  qrInstructBox: {
    backgroundColor: C.bg,
    padding: 10,
    borderRadius: 8,
    flexDirection: "row",
    gap: 6,
    alignItems: "flex-start",
  },
  qrInstructText: { flex: 1, fontSize: 11, color: C.ink2 },

  // Custom pane
  customPane: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 14,
    borderWidth: 1,
    borderColor: C.line,
    padding: 14,
    gap: 12,
  },
  customRef: {
    borderBottomWidth: 1,
    borderBottomColor: C.line,
    paddingVertical: 10,
    fontSize: 14,
    color: C.ink,
    ...(Platform.OS === "web" ? { outlineStyle: "none" as any } : {}),
  },
  customAmountRow: {
    flexDirection: "row",
    justifyContent: "space-between",
    paddingBottom: 10,
    borderBottomWidth: 1,
    borderBottomColor: C.line,
  },
  customAmountLabel: { fontSize: 14, color: C.ink2 },
  customAmountVal: { fontSize: 16, fontWeight: "700", color: C.ink },
  customGrid: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 10,
    marginTop: 6,
  },
  customOption: {
    width: "48%",
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    paddingHorizontal: 12,
    paddingVertical: 14,
    borderRadius: 24,
    borderWidth: 1,
    borderColor: C.line,
  },
  customOptionActive: { borderColor: C.brand, backgroundColor: C.brandTint },
  customEmpty: { fontSize: 13, color: C.ink2, textAlign: "center", paddingVertical: 20 },
  radio: {
    width: 18,
    height: 18,
    borderRadius: 9,
    borderWidth: 2,
    borderColor: C.lineStrong,
    alignItems: "center",
    justifyContent: "center",
  },
  radioActive: { borderColor: C.brand },
  radioInner: {
    width: 8,
    height: 8,
    borderRadius: 4,
    backgroundColor: C.brand,
  },
  customOptionText: { flex: 1, fontSize: 12, color: C.ink, fontWeight: "500" },

  // Credit pane
  creditPane: { padding: 16, gap: 14 },
  creditAmtRow: {
    flexDirection: "row", justifyContent: "space-between", alignItems: "center",
    paddingHorizontal: 16, paddingVertical: 14,
    backgroundColor: C.bg, borderRadius: 12,
  },
  creditAmtLabel: { fontSize: 14, color: C.ink2, fontWeight: "600" },
  creditAmtVal: { fontSize: 22, fontWeight: "700", color: C.ink },
  creditInput: {
    height: 46, paddingHorizontal: 14,
    backgroundColor: C.surface, borderWidth: 1, borderColor: C.line,
    borderRadius: 10, fontSize: 14, color: C.ink,
  },
  creditDivider: {
    fontSize: 12, fontWeight: "600", color: C.ink2,
    textAlign: "center", marginVertical: 4,
  },
  creditGrid: { flexDirection: "row", flexWrap: "wrap", gap: 8 },
  creditOption: {
    flexDirection: "row", alignItems: "center",
    paddingHorizontal: 12, paddingVertical: 12,
    backgroundColor: C.surface,
    borderWidth: 1, borderColor: C.line, borderRadius: 10,
    width: "48%",
    gap: 4,
  },
  creditOptionActive: { borderColor: C.brand, backgroundColor: C.brandTintSoft },
  creditOptionText: { fontSize: 13, color: C.ink, fontWeight: "600" },
  bankBadge: {
    width: 24, height: 24, borderRadius: 6, marginRight: 6,
    alignItems: "center", justifyContent: "center",
  },
  bankBadgeText: { color: C.surface, fontSize: 12, fontWeight: "700" },
  bankSubText: { fontSize: 10, color: C.ink3, fontWeight: "600" },
  summaryBox: {
    backgroundColor: C.bgSoft,
    padding: 12,
    borderRadius: 10,
    alignItems: "center",
    marginTop: 10,
  },
  summaryVal: {
    fontSize: 18,
    fontWeight: "700",
    color: C.ink,
    marginTop: 4,
  },

  // Payment right panel v2 (matching screenshot)
  netBoxV2: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 16,
    padding: 14,
    gap: 14,
    borderWidth: 1,
    borderColor: C.line,
  },
  rightPanelTop: {
    flex: 1,
    gap: 12,
  },
  rightPanelMiddle: {
    gap: 8,
  },
  guestRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    paddingBottom: 10,
    borderBottomWidth: 1,
    borderBottomColor: C.bg,
  },
  guestText: { fontSize: 13, color: C.ink2, fontWeight: "600" },
  netRowV2: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  netLabelV2: { fontSize: 13, color: C.ink2, fontWeight: "600" },
  netValV2: { fontSize: 18, color: C.ink, fontWeight: "700" },
  tapEqualRow: {
    flexDirection: "column",
    alignItems: "flex-start",
    gap: 2,
    backgroundColor: C.brandTintSoft,
    borderRadius: 12,
    paddingHorizontal: 12,
    paddingVertical: 10,
    borderWidth: 1,
    borderColor: C.okBorder,
  },
  tapEqualLabel: { fontSize: 12, color: C.brand, fontWeight: "600" },
  tapEqualVal: { fontSize: 18, color: C.danger, fontWeight: "700" },
  payConfirmBtn: {
    backgroundColor: C.brand,
    paddingVertical: 15,
    paddingHorizontal: 14,
    borderRadius: 12,
    alignItems: "center",
    justifyContent: "center",
    minHeight: 52,
  },
  payConfirmText: { color: C.surface, fontSize: 15, fontWeight: "700" },
  itemCountText: {
    fontSize: 11,
    color: C.ink2Soft,
    textAlign: "center",
    marginTop: 2,
    lineHeight: 16,
  },
  summaryCard: {
    paddingTop: 12,
    borderTopWidth: 1,
    borderTopColor: C.bg,
    gap: 4,
  },
  summaryLabel: { fontSize: 12, color: C.ink2Soft, fontWeight: "600" },
  summaryValue: { fontSize: 20, color: C.ink, fontWeight: "700" },

  // EDC marketing pane
  edcPane: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 14,
    borderWidth: 1,
    borderColor: C.line,
    padding: 24,
    alignItems: "center",
    gap: 14,
  },
  edcHero: {
    flexDirection: "row",
    alignItems: "center",
    gap: 14,
    marginVertical: 8,
  },
  edcTitle: {
    fontSize: 17,
    fontWeight: "700",
    color: C.ink,
    textAlign: "center",
    lineHeight: 24,
  },
  edcBody: {
    fontSize: 13,
    color: C.ink2,
    textAlign: "center",
    lineHeight: 20,
  },
  edcBy: { fontSize: 12, color: C.ink3 },
  edcRegister: {
    backgroundColor: C.brand,
    paddingVertical: 14,
    paddingHorizontal: 40,
    borderRadius: 10,
    marginTop: 8,
  },
  edcRegisterText: { color: C.surface, fontSize: 15, fontWeight: "700" },

  paymentFooter: {
    flexDirection: "row",
    alignItems: "center",
    padding: 16,
    gap: 16,
    borderTopWidth: 1,
    borderTopColor: C.line,
  },
  changeBox: { flex: 1 },
  changeLabel: { fontSize: 11, color: C.ink3 },
  changeVal: { fontSize: 20, fontWeight: "700", color: C.ink },
  confirmBtn: {
    flex: 1,
    backgroundColor: C.brand,
    paddingVertical: 16,
    borderRadius: 12,
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
  },
  confirmText: { color: C.surface, fontSize: 16, fontWeight: "700" },

  // Discount modal
  discountModal: {
    width: "92%",
    maxWidth: 520,
    backgroundColor: C.surface,
    borderRadius: 20,
    padding: 4,
    overflow: "hidden",
  },
  toggleRow: {
    flexDirection: "row",
    margin: 16,
    backgroundColor: C.bg,
    borderRadius: 10,
    padding: 4,
  },
  toggleBtn: { flex: 1, paddingVertical: 10, alignItems: "center", borderRadius: 8 },
  toggleBtnActive: { backgroundColor: C.surface },
  toggleText: { fontSize: 13, fontWeight: "600", color: C.ink3 },
  toggleTextActive: { color: C.ink },
  discountInput: {
    marginHorizontal: 16,
    backgroundColor: C.bgSoft,
    padding: 20,
    borderRadius: 12,
    alignItems: "center",
  },
  discountInputText: { fontSize: 32, fontWeight: "700", color: C.brand },
  quickRow: {
    flexDirection: "row",
    justifyContent: "space-around",
    marginVertical: 16,
    paddingHorizontal: 16,
  },
  quickPct: {
    width: 64,
    height: 64,
    borderRadius: 32,
    borderWidth: 2,
    borderColor: C.brand,
    alignItems: "center",
    justifyContent: "center",
  },
  quickPctText: { fontSize: 16, fontWeight: "700", color: C.brand },
  scanBarBtn: {
    flexDirection: "row",
    alignItems: "center",
    gap: 4,
    paddingHorizontal: 10,
    paddingVertical: 4,
    borderRadius: 6,
    backgroundColor: C.bg,
  },
  scanBarText: { fontSize: 10, color: C.ink2, fontWeight: "600" },
  discPad: {
    flexDirection: "row",
    flexWrap: "wrap",
    paddingHorizontal: 16,
    gap: 8,
  },
  discKey: {
    width: "31.5%",
    aspectRatio: 2,
    alignItems: "center",
    justifyContent: "center",
  },
  discKeyText: { fontSize: 26, fontWeight: "500", color: C.brand },
  doneBtn: {
    backgroundColor: C.brand,
    padding: 16,
    alignItems: "center",
    margin: 16,
    borderRadius: 12,
  },
  doneBtnText: { color: C.surface, fontSize: 16, fontWeight: "700" },

  // Customer modal
  customerModal: {
    width: "92%",
    maxWidth: 560,
    height: "80%",
    backgroundColor: C.surface,
    borderRadius: 20,
    overflow: "hidden",
  },
  cancelText: { color: C.danger, fontSize: 14, fontWeight: "600" },
  searchBox: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    margin: 16,
    backgroundColor: C.bg,
    borderRadius: 10,
    paddingHorizontal: 12,
    height: 40,
  },
  searchInput2: { flex: 1, fontSize: 14, color: C.ink, ...(Platform.OS === "web" ? { outlineStyle: "none" as any } : {}) },
  custRow: { flexDirection: "row", gap: 12, alignItems: "center", padding: 16 },
  custAvatar: {
    width: 48,
    height: 48,
    borderRadius: 24,
    alignItems: "center",
    justifyContent: "center",
  },
  custAvatarText: { color: C.surface, fontWeight: "700", fontSize: 18 },
  custRowName: { fontSize: 14, fontWeight: "600", color: C.ink },
  custRowPhone: { fontSize: 12, color: C.ink2, marginTop: 2 },
  custRowLast: { fontSize: 11, color: C.ink3, marginTop: 2 },
  sep: { height: 1, backgroundColor: C.bg, marginLeft: 76 },
  textInput: {
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 10,
    padding: 14,
    fontSize: 14,
    color: C.ink,
  },
  saveCustBtn: {
    backgroundColor: C.brand,
    padding: 14,
    borderRadius: 10,
    alignItems: "center",
  },
  saveCustText: { color: C.surface, fontSize: 15, fontWeight: "700" },

  // Order Hub
  orderHub: {
    width: "96%",
    height: "92%",
    backgroundColor: C.surface,
    borderRadius: 20,
    overflow: "hidden",
  },
  deliveryCtrl: { flexDirection: "row", alignItems: "center", gap: 10, flexWrap: "wrap" },
  deliveryCtrlNarrow: {
    paddingHorizontal: 16,
    paddingTop: 10,
    borderBottomWidth: 1,
    borderBottomColor: C.line,
    paddingBottom: 10,
  },
  delToggle: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 20,
    paddingHorizontal: 10,
    paddingVertical: 6,
  },
  delDot: { width: 10, height: 10, borderRadius: 5 },
  delText: { fontSize: 11, color: C.ink2, fontWeight: "600" },
  delMenu: {
    borderWidth: 1,
    borderColor: C.line,
    borderRadius: 20,
    paddingHorizontal: 12,
    paddingVertical: 6,
  },
  delMenuText: { fontSize: 11, color: C.ink2, fontWeight: "600" },
  hubTabs: {
    flexDirection: "row",
    marginHorizontal: 16,
    marginTop: 14,
    backgroundColor: C.bg,
    borderRadius: 10,
    padding: 4,
  },
  hubTab: { flex: 1, paddingVertical: 10, alignItems: "center", borderRadius: 8 },
  hubTabActive: { backgroundColor: C.surface },
  hubTabText: { fontSize: 13, color: C.ink3, fontWeight: "600" },
  hubTabTextActive: { color: C.ink },
  hubSearch: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    margin: 16,
    backgroundColor: C.bg,
    borderRadius: 10,
    padding: 12,
  },
  hubSearchText: { fontSize: 13, color: C.ink3 },
  kanban: { flex: 1, flexDirection: "row", paddingHorizontal: 12, paddingBottom: 16, gap: 10 },
  kanbanNarrow: { flex: 0, flexDirection: "column" },
  kanCol: { flex: 1, backgroundColor: C.bgSoft, borderRadius: 12, padding: 10 },
  kanColNarrow: { flex: 0, width: "100%" },
  kanHead: { flexDirection: "row", alignItems: "center", gap: 6, marginBottom: 12 },
  kanTitle: { flex: 1, fontSize: 13, fontWeight: "700", color: C.ink },
  kanCount: {
    minWidth: 22,
    height: 22,
    borderRadius: 11,
    alignItems: "center",
    justifyContent: "center",
    paddingHorizontal: 6,
  },
  kanCountText: { color: C.surface, fontSize: 11, fontWeight: "700" },
  orderCard: {
    backgroundColor: C.surface,
    borderRadius: 10,
    padding: 10,
    marginBottom: 8,
    borderWidth: 1,
    borderColor: C.line,
  },
  delBadge: {
    alignSelf: "flex-start",
    paddingHorizontal: 8,
    paddingVertical: 2,
    borderRadius: 4,
    marginBottom: 6,
  },
  delBadgeText: { fontSize: 9, fontWeight: "700", letterSpacing: 0.5 },
  orderRow: { flexDirection: "row", alignItems: "center", gap: 8 },
  grabPill: {
    backgroundColor: C.brand,
    paddingHorizontal: 8,
    paddingVertical: 3,
    borderRadius: 10,
  },
  grabText: { color: C.surface, fontSize: 10, fontWeight: "700" },
  orderNum: { fontSize: 14, fontWeight: "700", color: C.ink },
  orderMeta: { flexDirection: "row", gap: 12, marginTop: 8 },
  metaItem: { flexDirection: "row", alignItems: "center", gap: 3 },
  metaText: { fontSize: 11, color: C.ink2 },

  // Parked
  parkedModal: {
    width: "92%",
    maxWidth: 560,
    height: "70%",
    backgroundColor: C.surface,
    borderRadius: 20,
    overflow: "hidden",
  },
  parkBtn: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    padding: 14,
    margin: 16,
    backgroundColor: C.brandTint,
    borderRadius: 12,
    borderWidth: 2,
    borderColor: C.brand,
    borderStyle: "dashed",
  },
  parkBtnText: { color: C.brand, fontSize: 14, fontWeight: "700" },
  parkRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 10,
    padding: 14,
    backgroundColor: C.bgSoft,
    borderRadius: 12,
  },
  parkLabel: { fontSize: 14, fontWeight: "700", color: C.ink },
  parkSub: { fontSize: 11, color: C.ink3, marginTop: 2 },
  retrieveBtn: {
    backgroundColor: C.brand,
    paddingHorizontal: 14,
    paddingVertical: 8,
    borderRadius: 8,
  },
  retrieveBtnText: { color: C.surface, fontSize: 12, fontWeight: "700" },

  // Success
  successModal: {
    width: "92%",
    maxWidth: 520,
    backgroundColor: C.surface,
    borderRadius: R.modal,
    padding: 36,
  },
  // Green means money that actually landed — it appears here and nowhere
  // earlier in the flow, so the tick is unambiguous.
  successIcon: {
    width: 72,
    height: 72,
    borderRadius: 36,
    backgroundColor: C.okTint,
    alignItems: "center",
    justifyContent: "center",
  },
  successTitle: {
    fontSize: 30,
    fontWeight: "800",
    color: C.ink,
    letterSpacing: -1,
    marginTop: 24,
  },
  successOrder: { fontSize: 15.5, color: C.ink2Soft, marginTop: 8 },
  successTotal: {
    flexDirection: "row",
    alignItems: "baseline",
    justifyContent: "space-between",
    gap: 12,
    marginVertical: 24,
    paddingVertical: 20,
    borderTopWidth: 1,
    borderTopColor: C.line2,
    borderBottomWidth: 1,
    borderBottomColor: C.line2,
  },
  successTotalLbl: {
    ...MONO,
    fontSize: 10,
    letterSpacing: 1.3,
    color: C.ink2Soft,
  },
  successTotalVal: {
    fontSize: 34,
    fontWeight: "800",
    color: C.brand,
    letterSpacing: -1.2,
    flexShrink: 1,
  },
  successRow: {
    width: "100%",
    flexDirection: "row",
    justifyContent: "space-between",
    paddingVertical: 7,
  },
  successLabel: { fontSize: 14.5, color: C.ink2Soft },
  successVal: { fontSize: 14.5, color: C.ink, fontWeight: "600" },

  // Print status pill shown inside SuccessModal — tells the cashier
  // whether the local printer actually printed the receipt or whether
  // it got queued for retry because the printer was offline.
  printPill: {
    width: "100%",
    flexDirection: "row",
    alignItems: "center",
    gap: 11,
    paddingVertical: 14,
    paddingHorizontal: 17,
    borderRadius: R.control,
    marginTop: 16,
  },
  printPillNeutral: { backgroundColor: C.sunk },
  printPillOk: { backgroundColor: C.okTint },
  printPillWarn: { backgroundColor: C.warnTint },
  printPillText: { fontSize: 14.5, color: C.ink2, fontWeight: "700" },
  printPillSub: { fontSize: 11, color: C.warnDark, marginTop: 2 },

  // Selling gate (no open shift)
  shiftGate: {
    ...StyleSheet.absoluteFill,
    backgroundColor: "rgba(245,247,250,0.94)",
    alignItems: "center",
    justifyContent: "center",
    padding: 24,
  },
  shiftGateText: {
    fontSize: 21,
    color: C.ink,
    fontWeight: "800",
    letterSpacing: -0.5,
    textAlign: "center",
  },
  shiftGateBtn: {
    backgroundColor: C.brand,
    paddingHorizontal: 40,
    paddingVertical: 14,
    borderRadius: 10,
    alignItems: "center",
  },
  shiftGateBtnText: { color: C.surface, fontSize: 15, fontWeight: "700", letterSpacing: 1 },
  gateModalOverlay: {
    flex: 1,
    backgroundColor: C.scrim,
    alignItems: "center",
    justifyContent: "center",
    padding: 24,
  },
  gateModal: { width: "100%", maxWidth: 380, backgroundColor: C.surface, borderRadius: 16, overflow: "hidden" },
  gateModalHead: {
    flexDirection: "row", alignItems: "center", justifyContent: "space-between",
    paddingHorizontal: 16, paddingVertical: 14,
    borderBottomWidth: 1, borderBottomColor: C.bg,
  },
  gateModalTitle: { fontSize: 16, fontWeight: "700", color: C.ink },
  gateModalLabel: { fontSize: 13, color: C.ink2, fontWeight: "500" },
  gateModalInput: {
    borderWidth: 1, borderColor: C.line, borderRadius: 10,
    paddingHorizontal: 14, paddingVertical: 12, fontSize: 18, color: C.ink,
    ...(Platform.OS === "web" ? { outlineStyle: "none" as any } : {}),
  },

  // Drawer
  drawerOverlay: {
    flex: 1,
    backgroundColor: C.scrim,
    flexDirection: "row",
  },
  drawerPanel: {
    width: 360,
    height: "100%",
    backgroundColor: C.surface,
    padding: 24,
  },
  drawerTitle: { fontSize: 22, fontWeight: "700", color: C.ink },
  drawerSub: { fontSize: 13, color: C.ink3, marginTop: 4, marginBottom: 20 },
  drawerStats: { gap: 10 },
  statCard: {
    backgroundColor: C.bgSoft,
    borderRadius: 12,
    padding: 14,
    borderLeftWidth: 4,
    gap: 4,
  },
  statLabel: { fontSize: 11, color: C.ink3, fontWeight: "600" },
  statValue: { fontSize: 18, color: C.ink, fontWeight: "700" },
  drawerNote: { fontSize: 12, color: C.ink3, marginTop: 24, fontStyle: "italic" },
  drawerClose: {
    ...MARGIN_TOP_AUTO,
    padding: 14,
    backgroundColor: C.bg,
    borderRadius: 12,
    alignItems: "center",
  },
  drawerCloseText: { fontSize: 14, fontWeight: "600", color: C.ink2 },

  // ---------- Easy Pay pane ----------
  easyPayPane: {
    flex: 1,
    backgroundColor: C.brandTintSoft,
    borderRadius: 16,
    padding: 20,
    alignItems: "center",
    gap: 10,
  },
  easyPayThai: {
    fontSize: 22,
    fontWeight: "700",
    color: C.ink,
    textAlign: "center",
  },
  easyPayTitle: {
    fontSize: 30,
    fontWeight: "700",
    color: C.brand,
    textAlign: "center",
  },
  easyPayBadges: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 6,
    justifyContent: "center",
  },
  easyPayBadge: {
    backgroundColor: C.brand,
    paddingHorizontal: 12,
    paddingVertical: 5,
    borderRadius: 20,
  },
  easyPayBadgeText: { color: C.surface, fontSize: 12, fontWeight: "600" },
  easyPayCard: {
    flexDirection: "row",
    gap: 16,
    backgroundColor: C.surface,
    borderRadius: 14,
    padding: 16,
    alignItems: "center",
    width: "100%",
  },
  easyPayDevicePlaceholder: {
    width: 100,
    height: 80,
    alignItems: "center",
    justifyContent: "center",
  },
  easyPayBrandGrid: {
    flex: 1,
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 6,
  },
  easyPayBrandPill: {
    paddingHorizontal: 8,
    paddingVertical: 4,
    borderRadius: 6,
    minWidth: 36,
    alignItems: "center",
  },
  easyPayBrandText: { color: C.surface, fontSize: 10, fontWeight: "700" },
  easyPayRegister: {
    backgroundColor: C.brand,
    paddingVertical: 14,
    paddingHorizontal: 40,
    borderRadius: 30,
    marginTop: 4,
    width: "70%",
    alignItems: "center",
  },
  easyPayRegisterText: { color: C.surface, fontSize: 16, fontWeight: "700" },

  // ---------- PromptPay pane ----------
  promptPayPane: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 16,
    overflow: "hidden",
    alignItems: "center",
    gap: 16,
    paddingBottom: 20,
  },
  thaiQrHeader: {
    backgroundColor: "#0F2A5E",
    width: "100%",
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 10,
    paddingVertical: 14,
    paddingHorizontal: 16,
  },
  thaiQrTitle: {
    color: C.surface,
    fontSize: 18,
    fontWeight: "700",
    letterSpacing: 1,
    textAlign: "center",
  },
  promptPayLogoBox: {
    marginTop: 8,
    alignItems: "center",
  },
  promptPayLogoPill: {
    borderWidth: 2,
    borderColor: "#00457C",
    borderRadius: 8,
    paddingHorizontal: 16,
    paddingVertical: 8,
  },
  promptPayLogoText: {
    fontSize: 16,
    fontWeight: "700",
    color: "#00457C",
    letterSpacing: 0.5,
  },
  promptPayInvalid: {
    fontSize: 16,
    fontWeight: "600",
    color: C.danger,
    textAlign: "center",
  },
  promptPayHint: {
    fontSize: 13,
    color: C.ink2,
    textAlign: "center",
    lineHeight: 20,
  },
  printQrBtn: {
    flexDirection: "row",
    alignItems: "center",
    gap: 6,
    borderWidth: 1,
    borderColor: C.lineStrong,
    borderRadius: 8,
    paddingVertical: 10,
    paddingHorizontal: 20,
    ...MARGIN_TOP_AUTO,
  },
  printQrText: { fontSize: 14, color: C.ink2, fontWeight: "600" },

  // ---------- QR Kbank pane ----------
  qrKbankPane: {
    flex: 1,
    backgroundColor: C.surface,
    borderRadius: 16,
    overflow: "hidden",
    alignItems: "center",
    gap: 12,
    paddingBottom: 20,
  },
  kbankBrandRow: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 6,
    justifyContent: "center",
    paddingHorizontal: 12,
  },
  kbankBrandPill: {
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 14,
  },
  kbankBrandText: { color: C.surface, fontSize: 12, fontWeight: "600" },
  kbankSupportText: {
    fontSize: 13,
    color: C.ink2,
    textAlign: "center",
    paddingHorizontal: 12,
    lineHeight: 20,
  },
  kbankByRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
  },
  kbankByLabel: { fontSize: 13, color: C.ink2 },
  kbankLogoPill: {
    paddingHorizontal: 10,
    paddingVertical: 4,
    borderRadius: 10,
  },
  kbankLogoText: { color: C.surface, fontSize: 12, fontWeight: "700" },
  kbankIllustration: {
    width: 80,
    height: 80,
    alignItems: "center",
    justifyContent: "center",
  },
  kbankRegisterBtn: {
    backgroundColor: C.brand,
    width: "90%",
    paddingVertical: 14,
    borderRadius: 10,
    alignItems: "center",
    ...MARGIN_TOP_AUTO,
  },
  kbankRegisterText: { color: C.surface, fontSize: 15, fontWeight: "700" },

  // ---------- EDC pane additions ----------
  edcHeroRow: {
    flexDirection: "row",
    alignItems: "center",
    justifyContent: "center",
    gap: 8,
    paddingHorizontal: 8,
    marginBottom: 4,
  },
  edcDeviceGroup: {
    flexDirection: "row",
    alignItems: "flex-end",
    gap: 4,
  },
  edcArrowWrap: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    height: 40,
  },
  edcArrowLine: {
    position: "absolute",
    left: 0,
    right: 0,
    height: 2,
    backgroundColor: C.brand,
  },
  edcArrowLabel: {
    backgroundColor: C.surface,
    paddingHorizontal: 6,
    fontSize: 11,
    color: C.brand,
    fontWeight: "600",
  },
  edcByRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
    marginTop: 8,
  },

  // ---------- Custom pane additions ----------
  customRefRow: {
    flexDirection: "row",
    alignItems: "center",
    borderBottomWidth: 1,
    borderBottomColor: C.line,
    paddingVertical: 10,
    paddingHorizontal: 2,
    gap: 8,
  },
  customRefLabel: {
    fontSize: 14,
    color: C.ink2Soft,
    minWidth: 70,
  },
  customRefInput: {
    flex: 1,
    fontSize: 14,
    color: C.ink,
    textAlign: "right",
    outlineStyle: "none" as any,
  },

  // ---------- Beam pane ----------
  beamPane: {
    flex: 1,
    padding: 16,
    gap: 12,
    alignItems: "stretch",
  },
  beamHeader: {
    flexDirection: "row",
    alignItems: "center",
    gap: 12,
    paddingBottom: 12,
    borderBottomWidth: 1,
    borderBottomColor: C.line,
  },
  beamLogoBox: {
    width: 44,
    height: 44,
    borderRadius: 10,
    backgroundColor: C.brandTint,
    alignItems: "center",
    justifyContent: "center",
  },
  beamTitle: { fontSize: 16, fontWeight: "700", color: C.ink },
  beamSub: { fontSize: 12, color: C.ink2Soft, marginTop: 2 },
  beamIdleBox: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    gap: 12,
    paddingVertical: 24,
  },
  beamIdleText: { fontSize: 13, color: C.ink3, textAlign: "center" },
  beamQrBox: {
    flex: 1,
    alignItems: "center",
    justifyContent: "center",
    gap: 12,
  },
  beamQrImage: { width: 200, height: 200 },
  beamWaiting: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
  },
  beamWaitingText: { fontSize: 13, color: C.ink2 },
  beamAmount: {
    fontSize: 22,
    fontWeight: "700",
    color: C.ink,
    textAlign: "center",
    paddingTop: 8,
    borderTopWidth: 1,
    borderTopColor: C.line,
  },
  beamRetryBtn: {
    backgroundColor: C.danger,
    paddingHorizontal: 24,
    paddingVertical: 10,
    borderRadius: 8,
    marginTop: 8,
  },
  beamRetryText: { color: C.surface, fontWeight: "700", fontSize: 14 },
  beamCancelBtn: {
    borderWidth: 1,
    borderColor: C.lineStrong,
    paddingHorizontal: 20,
    paddingVertical: 8,
    borderRadius: 8,
    marginTop: 4,
  },
  beamCancelText: { color: C.ink2Soft, fontSize: 13 },
  beamWaitingHint: {
    backgroundColor: C.warnTint,
    color: C.warnDark,
    fontSize: 13,
    textAlign: "center",
    paddingVertical: 8,
    paddingHorizontal: 14,
  },

  // Omise credit-card fee + VAT breakdown
  feeBreakdown: {
    marginTop: 8,
    paddingTop: 8,
    borderTopWidth: 1,
    borderTopColor: C.line,
    gap: 4,
  },
  feeRow: { flexDirection: "row", justifyContent: "space-between", alignItems: "center" },
  feeLabel: { fontSize: 13, color: C.ink2 },
  feeVal: { fontSize: 13, color: C.ink2, fontWeight: "600" },
  feeLabelMuted: { fontSize: 12, color: C.ink3, paddingLeft: 10 },
  feeValMuted: { fontSize: 12, color: C.ink3 },
  feeRowTotal: {
    marginTop: 4,
    paddingTop: 6,
    borderTopWidth: 1,
    borderTopColor: C.line,
  },
  feeTotalLabel: { fontSize: 15, fontWeight: "700", color: C.ink },
  feeTotalVal: { fontSize: 16, fontWeight: "800", color: C.brand },
});
