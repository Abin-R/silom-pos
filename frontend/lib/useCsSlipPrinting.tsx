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

import { useEffect, useRef, useState } from "react";
import { apiFetch } from "./api";
import { loadLocalPrinterConfig, loadPackerPrinterConfig, printerForSlip } from "./localPrinterConfig";
import { setBusy as setOtaBusy } from "./otaAutoUpdate";
import type { CsSlip, PrinterConfig, ReceiptOrder, ReceiptShop } from "./starPrinter";

const POLL_MS = 30_000;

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

function toReceiptOrder(slip: CsSlip): ReceiptOrder {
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
        if (!cancelled) setAllowed(!!b?.is_cs);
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
  }, [enabled, allowed]);
}
