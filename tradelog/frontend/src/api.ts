const TOKEN_KEY = "tl_token";

export const auth = {
  get: () => { try { return localStorage.getItem(TOKEN_KEY); } catch { return null; } },
  set: (t: string) => { try { localStorage.setItem(TOKEN_KEY, t); } catch { /* ignore */ } },
  clear: () => { try { localStorage.removeItem(TOKEN_KEY); } catch { /* ignore */ } },
};

export async function api<T = any>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { ...(opts.headers as Record<string, string>) };
  const t = auth.get();
  if (t) headers.Authorization = `Bearer ${t}`;
  if (opts.body && !(opts.body instanceof FormData)) headers["Content-Type"] = "application/json";
  const res = await fetch(`/api${path}`, { ...opts, headers });
  if (res.status === 401 && path !== "/auth/login") {
    auth.clear();
    window.location.href = "/login";
    throw new Error("Please log in");
  }
  if (!res.ok) {
    const txt = await res.text();
    let msg = txt;
    try { msg = JSON.parse(txt).detail ?? txt; } catch { /* plain text */ }
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return res.json();
}

export const qs = (o: Record<string, any>) => {
  const p = new URLSearchParams();
  Object.entries(o).forEach(([k, v]) => { if (v !== undefined && v !== null && v !== "") p.set(k, String(v)); });
  const s = p.toString();
  return s ? `?${s}` : "";
};

const inrFmt = new Intl.NumberFormat("en-IN", { style: "currency", currency: "INR", maximumFractionDigits: 0 });
export const inr = (v: number | null | undefined) => (v === null || v === undefined ? "–" : inrFmt.format(v));
export const num = (v: number | null | undefined, d = 2) => (v === null || v === undefined ? "–" : v.toLocaleString("en-IN", { maximumFractionDigits: d }));
export const pnlClass = (v: number | null | undefined) => (v === null || v === undefined ? "" : v > 0 ? "pos" : v < 0 ? "neg" : "");
export const fmtDT = (s: string | null) => (s ? new Date(s).toLocaleString("en-IN", { day: "2-digit", month: "short", hour: "2-digit", minute: "2-digit", hour12: false }) : "–");
export const todayISO = () => {
  const d = new Date();
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
};

export type Tag = { id: number; name: string; kind: string };
export type Strategy = { id: number; name: string; description: string | null; rules: string[]; active: boolean };
export type Trade = {
  key: string; tradingsymbol: string; exchange: string; segment: string; product: string | null;
  direction: "LONG" | "SHORT"; status: "OPEN" | "CLOSED" | "UNMATCHED";
  entry_time: string | null; exit_time: string | null; qty: number; open_qty: number;
  avg_entry: number | null; avg_exit: number | null; gross_pnl: number | null; charges: number;
  net_pnl: number | null; r_multiple: number | null; holding: string | null; time_bucket: string;
  strategy_id: number | null; strategy: string | null; emotion: string | null; followed_plan: boolean | null;
  rules_checked: string[] | null; rating: number | null; stop_loss: number | null; target: number | null;
  notes: string | null; screenshot: string | null; tags: Tag[]; reviewed: boolean;
};

export const EMOTIONS = ["Calm", "Disciplined", "Confident", "Anxious", "Greedy", "Fearful", "FOMO", "Revenge", "Bored", "Tired"];
