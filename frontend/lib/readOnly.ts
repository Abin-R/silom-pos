// Read-only mode for the CS team branch's tablet.
//
// The customer-service branch (`is_cs` in the backoffice) keeps one tablet
// whose only job is printing the CS kitchen slips (lib/useCsSlipPrinting.tsx).
// Everything that branch sells is rung up by the backoffice, so on that tablet
// nobody — admin or cashier — may sell or change anything.  The server is the
// real gate (bravepos_api.middleware.CsTillReadOnlyMiddleware answers every
// write with 403 `read_only_branch`); this file only lets the screens hide the
// buttons that would be refused.
//
// The flag comes with the sign-in answer (`branch.is_cs`, stored under
// bravepos:auth:v1).  A session that started before the server sent it — a
// tablet that resumed after an update without signing in again — asks
// `GET /branches` once instead.

import AsyncStorage from "@react-native-async-storage/async-storage";
import { createContext, useContext, useEffect, useState } from "react";
import { apiFetch } from "./api";

const AUTH_KEY = "bravepos:auth:v1";

let cache: { token: string; value: boolean } | null = null;

export async function loadReadOnly(): Promise<boolean> {
  let parsed: any = null;
  try {
    const raw = await AsyncStorage.getItem(AUTH_KEY);
    parsed = raw ? JSON.parse(raw) : null;
  } catch {
    return false;
  }
  const token: string | undefined = parsed?.token;
  const branch = parsed?.branch;
  if (!token || !branch?.id) return false;
  if (typeof branch.is_cs === "boolean") return branch.is_cs;
  if (cache?.token === token) return cache.value;
  try {
    const res = await apiFetch("/branches");
    if (!res.ok) return false;
    const list = await res.json();
    const found = (Array.isArray(list) ? list : []).find(
      (b: any) => String(b?.id) === String(branch.id),
    );
    const value = !!found?.is_cs;
    cache = { token, value };
    return value;
  } catch {
    // The server still refuses every write, so a wrong guess here only
    // shows a button that will answer "read-only".
    return false;
  }
}

/** The same answer from this tablet alone, never the network: for the app
 *  lock (app/_layout.tsx), which must not wait on wifi that is still waking
 *  up.  A session saved before the server sent the flag counts as not CS,
 *  unless a screen has already asked the server during this run. */
export async function savedReadOnly(): Promise<boolean> {
  try {
    const raw = await AsyncStorage.getItem(AUTH_KEY);
    const parsed = raw ? JSON.parse(raw) : null;
    if (!parsed?.token || !parsed?.branch?.id) return false;
    if (typeof parsed.branch.is_cs === "boolean") return parsed.branch.is_cs;
    return cache !== null && cache.token === parsed.token ? cache.value : false;
  } catch {
    return false;
  }
}

/** True when the signed-in branch is the CS team branch. Loads once per mount. */
export function useReadOnly(): boolean {
  const [readOnly, setReadOnly] = useState(false);
  useEffect(() => {
    let cancelled = false;
    loadReadOnly().then((v) => { if (!cancelled) setReadOnly(v); });
    return () => { cancelled = true; };
  }, []);
  return readOnly;
}

/** Handed down by a screen that called useReadOnly, so its sections can read it. */
export const ReadOnlyContext = createContext(false);

export function useReadOnlyFlag(): boolean {
  return useContext(ReadOnlyContext);
}
