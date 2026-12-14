// Prints the kitchen slips for customer-service (CS) orders.
//
// CS orders are taken in the backoffice, not on a till, so their slips come
// out of the one tablet signed in to the CS branch ("Biohouse CS team"): this
// hook polls the backend and prints whatever it is handed.  Same contract as
// useSelfOrderPrinting: `GET /api/cs-slips/pending` *claims* the slips it
// returns, so two tablets at the branch never both print one, and a failed
// print is printerQueue's to retry — never re-poll for it.  A slip that is
// lost anyway is asked for again from the backoffice ("Print slip again").
//
// Which slips come back is the server's decision (bravepos.cs_orders): an
// order 48 h before its time, then a REPRINT when it is edited or CS asks,
// and a CANCELLED slip when a printed order is cancelled.
//
// Mount this ONCE, in pos.tsx only, for the same reason as the self-order
// poller: /pos and /admin can be mounted together.
//
// Android + Epson (the CS tablet): the polling and printing run in a native
// foreground service (CsSlipService in plugins/native/bravepos-printer), so
// slips keep printing with the screen locked, the app in the background or
// swiped away, and after a restart — what the old Shopster POS app's
// background job did.  It confirms each slip it printed, so a slip the
// printer missed comes back.  This hook only starts it and keeps its sign-in
// and printer settings current.  An older build without the service, and
// iOS, poll here while the app is open, as before.

import { useEffect, useRef, useState } from "react";
import { NativeModules, Platform } from "react-native";
import { API_ROOT, apiFetch, getAuthToken } from "./api";
import { loadLocalPrinterConfig, loadPackerPrinterConfig, printerForSlip } from "./localPrinterConfig";
import { setBusy as setOtaBusy } from "./otaAutoUpdate";
import type { CsSlip, PrinterConfig, ReceiptOrder, ReceiptShop } from "./starPrinter";

const POLL_MS = 60_000;   // owner, 2026-12-08

// The Android printer module with the background service, or null (iOS, or a
// build from before it).
function backgroundPrinter(): any | null {
  if (Platform.OS !== "android") return null;
  const m = (NativeModules as any).BravePosPrinter;
  return m && typeof m.startCsSlipService === "function" ? m : null;
}

type PrintFn = (
  config: PrinterConfig,
  order: ReceiptOrder,
  shop: ReceiptShop,
) => Promise<{ ok: true } | { ok: false; error: string }>;

// The print queue drops a job whose order_number and doc_type match one it
// already holds.  A REPRINT must never be dropped as a copy of the first slip
// still waiting for a printer that was off, so every slip gets its own key.
export function csSlipJobKey(slip: CsSlip, at: number): string {
  return `${slip.reference}-${slip.kind}-${at}`;
}

export function toReceiptOrder(slip: CsSlip): ReceiptOrder {
  const now = Date.now();
  return {
    order_number: csSlipJobKey(slip, now),
    doc_type: "cs_slip",
    cs_slip: slip,
    items: slip.items.map((i) => ({ name: i.name, qty: i.qty, price: 0, addon: i.addon })),
    total: 0,
    created_at_local: new Date(now).toLocaleString("en-GB"),
  };
}

export function useCsSlipPrinting(
  printReceipt: PrintFn,
  enabled: boolean = true,
  branchId?: string,
) {
  const printRef = useRef(printReceipt);
  useEffect(() => { printRef.current = printReceipt; }, [printReceipt]);

  // Only the CS branch has these slips; every other branch never polls.
  // null: not known yet (the branch list is loading).
  const [allowed, setAllowed] = useState<boolean | null>(null);
  useEffect(() => {
    let cancelled = false;
    // Sign-in still loading: unknown, so a running background printer is left alone.
    if (!enabled) { setAllowed(null); return; }
    if (!branchId) { setAllowed(false); return; }
    (async () => {
      try {
        const res = await apiFetch("/branches");
        if (!res.ok || cancelled) return;   // unknown: leave things as they are
        const list = await res.json();
        const b = (Array.isArray(list) ? list : []).find(
          (x: any) => String(x?.id) === String(branchId),
        );
        if (!cancelled) setAllowed(!!b?.is_cs);
      } catch {
        // Fail closed for polling here, but a network blip must not stop the
        // background printer: unknown, not "no".
        if (!cancelled) setAllowed(null);
      }
    })();
    return () => { cancelled = true; };
  }, [enabled, branchId]);

  // Android: hand the work to the background service.
  const [background, setBackground] = useState<boolean | null>(null);
  useEffect(() => {
    const native = backgroundPrinter();
    if (!native) { setBackground(false); return; }
    if (allowed === false) {
      // Not the CS branch (or signed out): no background printing here.
      native.stopCsSlipService().catch(() => {});
      setBackground(false);
      return;
    }
    if (!enabled || allowed !== true) return;
    let stopped = false;
    let prepared = false;
    const sync = async () => {
      try {
        const cfg = await loadLocalPrinterConfig();
        const packerCfg = await loadPackerPrinterConfig();
        const printer = printerForSlip("packer", cfg, packerCfg);
        const token = await getAuthToken();
        if (stopped) return;
        if (!printer.enabled || !printer.identifier || !token) {
          // No printer: do not claim slips this tablet cannot print.
          await native.stopCsSlipService();
          setBackground(true);
          return;
        }
        await native.startCsSlipService({
          apiRoot: API_ROOT, token, printer: printer.identifier,
          rightPad: printer.receiptRightPad ?? null, intervalMs: POLL_MS,
        });
        setBackground(true);
        if (!prepared) {
          prepared = true;
          native.prepareBackgroundPrinting().catch(() => {});
        }
      } catch (e) {
        console.warn("CS slip background printer did not start; printing while the app is open", e);
        if (!stopped) setBackground(false);
      }
    };
    sync();
    // Keeps the service's sign-in and printer current while the app is open.
    // Not stopped on unmount: closing the app must not stop the printing.
    const timer = setInterval(sync, POLL_MS);
    return () => { stopped = true; clearInterval(timer); };
  }, [enabled, allowed]);

  useEffect(() => {
    if (!enabled || allowed !== true || background !== false) return;
    let stopped = false;
    let busy = false;

    const tick = async () => {
      if (stopped || busy) return;
      busy = true;
      try {
        const cfg = await loadLocalPrinterConfig();
        const packerCfg = await loadPackerPrinterConfig();
        // The kitchen's printer: the packer printer when the tablet has one.
        const printer = printerForSlip("packer", cfg, packerCfg);
        // No printer: do not claim slips this tablet cannot print.
        if (!printer.enabled || !printer.identifier) return;

        const res = await apiFetch("/cs-slips/pending");
        if (!res.ok || stopped) return;
        const slips: CsSlip[] = await res.json();
        if (!slips?.length) return;
        setOtaBusy("cs-slip", true);

        const shopRes = await apiFetch("/settings");
        const shop = shopRes.ok ? await shopRes.json() : {};

        for (const slip of slips) {
          if (stopped) return;
          const r = await printRef.current(printer, toReceiptOrder(slip), shop);
          if (!r.ok) {
            // Queued by useStarPrinter for retry; nothing else to do.
            console.warn(`CS slip ${slip.reference} (${slip.kind}) print queued:`, r.error);
          }
        }
      } catch (e) {
        console.warn("CS slip poll failed", e);
      } finally {
        busy = false;
        setOtaBusy("cs-slip", false);
      }
    };

    tick();
    const timer = setInterval(tick, POLL_MS);
    return () => { stopped = true; clearInterval(timer); };
  }, [enabled, allowed, background]);
}
