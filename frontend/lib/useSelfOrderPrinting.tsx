// Auto-prints receipts for orders customers placed on their own phones.
//
// Printing is client-side — the Epson native module lives in this app, not on
// the server — so a self-order's slip can only come out of a tablet that asks
// for it. This hook is that asker: it polls the backend, and whatever it is
// handed, it prints.
//
// The backend decides who prints what. `GET /api/self-orders/pending` *claims*
// the rows it returns, so two tablets at one branch can both poll and only one
// is ever given a given order. Do not add client-side dedupe here and do not
// re-poll on failure hoping for a retry — printerQueue already owns retries,
// and a second physical receipt with the same queue number is a customer
// dispute at the counter. A missing one is recoverable via admin Reprint.
//
// Mount this ONCE, in pos.tsx only: in an expo-router stack /pos and /admin can
// be mounted at the same time, and two pollers would print every slip twice.

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "./api";
import { loadLocalPrinterConfig, loadPackerPrinterConfig, printerForSlip } from "./localPrinterConfig";
import { setBusy as setOtaBusy } from "./otaAutoUpdate";
import type { PrinterConfig, ReceiptOrder, ReceiptShop } from "./starPrinter";

const POLL_MS = 10_000;

type PrintFn = (
  config: PrinterConfig,
  order: ReceiptOrder,
  shop: ReceiptShop,
) => Promise<{ ok: true } | { ok: false; error: string }>;

type ApiOrder = {
  order_number: string;
  queue_number?: number | null;
  receipt_order_type?: string;
  items: Array<{ name: string; qty: number; price: number }>;
  // The free items given with the order (dry ice), sent only where the branch
  // prints them on the slip; [] everywhere else.
  free_items?: { name: string; qty: number }[];
  subtotal?: number;
  discount_amount?: number;
  vat_amount?: number;
  processing_fee?: number;
  processing_fee_vat?: number;
  total: number;
  payment_method?: string;
  paid_amount?: number;
  created_at?: string;
  staff?: string;
  branch_pos_id?: string;
};

function toReceiptOrder(o: ApiOrder): ReceiptOrder {
  return {
    order_number: o.order_number,
    // This branch's RD machine number; blank omits the POS ID line.
    branch_pos_id: o.branch_pos_id || "",
    // Server-assigned, per branch per day. Without this the receipt falls back
    // to slicing the global order_number, and the number on the paper wouldn't
    // match the one the customer was shown on their phone.
    queue_number: o.queue_number ?? undefined,
    source: o.receipt_order_type,
    // Then the free items, "ฟรี" in place of an amount and not in the item
    // count — on both slips, as they go in the bag.
    items: [
      ...(o.items || []).map((i) => ({
        name: i.name,
        qty: Number(i.qty) || 0,
        price: Number(i.price) || 0,
      })),
      ...(o.free_items || []).map((f) => ({
        name: f.name,
        qty: Number(f.qty) || 0,
        price: 0,
        free: true,
      })),
    ],
    subtotal: Number(o.subtotal) || 0,
    discount_amount: Number(o.discount_amount) || 0,
    vat_amount: Number(o.vat_amount) || 0,
    processing_fee: Number(o.processing_fee) || 0,
    processing_fee_vat: Number(o.processing_fee_vat) || 0,
    total: Number(o.total) || 0,
    payment_method: o.payment_method || "",
    paid_amount: Number(o.paid_amount) || 0,
    change: 0,                       // paid in full via the gateway
    created_at_local: o.created_at
      ? new Date(o.created_at).toLocaleString("en-GB")
      : new Date().toLocaleString("en-GB"),
    staff: o.staff || "Self Order",
  };
}

/**
 * @param printReceipt  from usePrinter(), the app's one printer in the root
 *                      layout — do NOT mount a second useStarPrinter, it would
 *                      create a second hidden overlay for view-shot to fight over.
 * @returns             whether this is a high-volume branch (self_order_enabled),
 *                      so the cashier's checkout can print a packer slip too
 *                      without asking the server a second time.
 */
export function useSelfOrderPrinting(
  printReceipt: PrintFn,
  activeBranchName?: string,
  enabled: boolean = true,
  branchId?: string,
) {
  // Keep the latest values without restarting the interval on every render.
  const printRef = useRef(printReceipt);
  const branchRef = useRef(activeBranchName);
  useEffect(() => { printRef.current = printReceipt; }, [printReceipt]);
  useEffect(() => { branchRef.current = activeBranchName; }, [activeBranchName]);

  // Does THIS branch use self-ordering at all?  Branches with the feature off
  // (e.g. biohouse) must behave exactly as before: no polling, no printing,
  // nothing. We check once per branch rather than polling blindly.
  const [allowed, setAllowed] = useState(false);
  useEffect(() => {
    let cancelled = false;
    if (!enabled || !branchId) { setAllowed(false); return; }
    (async () => {
      try {
        const res = await apiFetch("/branches");
        if (!res.ok || cancelled) return;
        const list = await res.json();
        const b = (Array.isArray(list) ? list : []).find(
          (x: any) => String(x?.id) === String(branchId),
        );
        if (!cancelled) setAllowed(!!b?.self_order_enabled);
      } catch {
        if (!cancelled) setAllowed(false);   // fail closed
      }
    })();
    return () => { cancelled = true; };
  }, [enabled, branchId]);

  useEffect(() => {
    if (!enabled || !allowed) return;
    let stopped = false;
    let busy = false;

    const tick = async () => {
      // Skip if the previous tick is still printing — the poll claims rows, so
      // overlapping ticks would claim work we haven't printed yet.
      if (stopped || busy) return;
      busy = true;
      try {
        const cfg = await loadLocalPrinterConfig();
        const packerCfg = await loadPackerPrinterConfig();
        // Both of a self-order's slips come out at the packer's station, which
        // is where the order gets made up and handed over.  With no packer
        // printer this falls back to the customer printer.
        const printer = printerForSlip("packer", cfg, packerCfg);
        if (!printer.enabled || !printer.identifier) return;  // no printer on this tablet

        const res = await apiFetch("/self-orders/pending");
        if (!res.ok || stopped) return;
        const orders: ApiOrder[] = await res.json();
        if (!orders?.length) return;
        // The server has handed these over as ours to print; an update
        // restart before they are out would lose them (lib/otaAutoUpdate).
        setOtaBusy("self-order", true);

        const shopRes = await apiFetch("/settings");
        const shop = shopRes.ok ? await shopRes.json() : {};
        // Settings.branch is a shop-wide default ("Main"), not this tablet's
        // branch — same override the cashier's own print path does.
        if (branchRef.current) shop.branch = branchRef.current;

        for (const o of orders) {
          if (stopped) return;
          // Sequential on purpose. useStarPrinter queues these, but awaiting
          // each keeps the order deterministic and the log readable.
          // Two slips per self-order: the customer's receipt, then the
          // packer's copy that goes with the bag.
          const receipt = toReceiptOrder(o);
          for (const order of [receipt, { ...receipt, doc_type: "packer" as const }]) {
            const r = await printRef.current(printer, order, shop);
            if (!r.ok) {
              // Not dropped — useStarPrinter has persisted it to printerQueue
              // and will retry. Nothing to do but note it.
              console.warn(`self-order ${o.order_number} ${order.doc_type ?? "receipt"} print queued:`, r.error);
            }
          }
        }
      } catch (e) {
        console.warn("self-order poll failed", e);
      } finally {
        busy = false;
        setOtaBusy("self-order", false);
      }
    };

    tick();
    const timer = setInterval(tick, POLL_MS);
    return () => { stopped = true; clearInterval(timer); };
  }, [enabled, allowed]);

  return allowed;
}
