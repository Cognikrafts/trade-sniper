"""Trade simulator on daily OHLC (FR-BT-01..03), vectorised over many candidate trades.

Bar 0 is the decision day (levels come from the previous period). Rules:
- An order lives for `window` bars. Before it fills, an open at/below SL or at/above T1 cancels it (FR-EVT-04).
- Entry at TC: a limit order when the bar opens above TC (fills if the low reaches TC), a stop order when it opens
  below (fills if the high reaches TC). Breakout: a stop order, filled at the open when it gaps above (FR-BT-03).
- On the fill bar, SL and a target inside the same bar: SL first (FR-BT-02). On later bars, SL first again, and a gap
  through a level fills at the open.
- T1 sells t1_fraction; the rest aims for T2 with its stop at entry. Still open after `hold` bars counted from the
  fill bar: out at that bar's close.
"""
from __future__ import annotations

import numpy as np

CANCELLED, UNFILLED, FILLED = 0, 1, 2


def simulate(entry, sl, t1, t2, kind, O, H, L, Cl, t1_fraction=1.0, cancel_on_gap=True, window=1, hold=None):
    """entry/sl/t1/t2: (n,) adjusted prices; kind: (n,) 'tc' or 'breakout'; O/H/L/Cl: (n, K) bars from the decision
    day on (NaN where the stock has no bar), K >= window + hold - 1. Returns (n,) arrays plus 'mtm' (n, K): the
    cumulative gross P&L per share at each bar's close (realised + open part marked at the close; NaN before fill)."""
    n, K = O.shape
    hold = K - window + 1 if hold is None else hold
    E, S, T1, T2 = (np.asarray(x, float) for x in (entry, sl, t1, t2))
    is_bo = np.asarray(kind) == "breakout"
    f1 = float(t1_fraction)
    status = np.full(n, UNFILLED)
    fill = np.full(n, np.nan)
    fill_k = np.full(n, -10_000)
    exit_k = np.full(n, -1)
    open_frac = np.zeros(n)
    realised = np.zeros(n)
    exit_value = np.zeros(n)
    sells = np.zeros(n)
    stop = S.copy()
    phase2 = np.zeros(n, bool)
    hit_sl, hit_t1, hit_t2 = (np.zeros(n, bool) for _ in range(3))
    v_alive = np.zeros(n, bool)                     # virtual path, ignoring exits: did T2 come before the SL?
    reach_t2 = np.zeros(n, bool)
    reason = np.full(n, "", dtype=object)
    days = np.full(n, np.nan)
    last_close = np.full(n, np.nan)
    mtm = np.full((n, K), np.nan)

    def close_out(mask, px, why, k):
        nonlocal realised, exit_value, open_frac
        realised += np.where(mask, open_frac * (px - fill), 0)
        exit_value += np.where(mask, open_frac * px, 0)
        sells[mask] += 1
        reason[mask] = why if isinstance(why, str) else why[mask]
        days[mask] = k - fill_k[mask] + 1
        exit_k[mask] = k
        open_frac = np.where(mask, 0.0, open_frac)

    for k in range(K):
        ok, hk, lk, ck = O[:, k], H[:, k], L[:, k], Cl[:, k]
        bar = ~np.isnan(ok)
        # ---- pending orders
        pend = (status == UNFILLED) & (k < window) & bar
        if cancel_on_gap:
            c = pend & ((ok <= S) | (ok >= T1))
            status[c] = CANCELLED
            pend &= ~c
        lim = ~is_bo & (ok >= E)
        fresh = pend & np.where(lim, lk <= E, hk >= E)
        fill = np.where(fresh, np.where(is_bo, np.maximum(ok, E), E), fill)
        status[fresh] = FILLED
        fill_k[fresh] = k
        open_frac[fresh] = 1.0
        v_alive |= fresh
        vin = v_alive & bar & (k <= fill_k + hold - 1)
        vstop = vin & (lk <= S)
        vt2 = vin & ~vstop & (hk >= T2)
        reach_t2 |= vt2
        v_alive &= ~(vstop | vt2)
        live = (open_frac > 0) & bar
        # ---- stop (SL first)
        px_stop = np.where(fresh, stop, np.minimum(ok, stop))
        out = live & (lk <= stop)
        hit_sl |= out & ~phase2
        close_out(out, px_stop, np.where(phase2, "be_stop", "sl"), k)
        live &= ~out
        # ---- T1 (phase 1)
        px_t1 = np.where(fresh, T1, np.maximum(ok, T1))
        t1now = live & ~phase2 & (hk >= T1)
        hit_t1 |= t1now
        sold = np.where(t1now, open_frac * (f1 if f1 < 1 else 1.0), 0.0)
        realised += sold * (np.where(t1now, px_t1, 0) - np.nan_to_num(fill))
        exit_value += sold * np.where(t1now, px_t1, 0)
        sells[t1now] += 1
        open_frac = open_frac - sold
        full = t1now & (open_frac <= 1e-12)
        open_frac[full] = 0.0
        reason[full] = "t1"
        days[full] = k - fill_k[full] + 1
        exit_k[full] = k
        part = t1now & ~full
        phase2 |= part
        stop = np.where(part, E, stop)
        # ---- remainder to T2 (same bar allowed right after T1)
        px_t2 = np.where(fresh | part, T2, np.maximum(ok, T2))
        t2now = phase2 & (open_frac > 0) & bar & (hk >= T2)
        hit_t2 |= t2now
        close_out(t2now, px_t2, "t2", k)
        # ---- time exit at the close of the last holding bar
        has_c = ~np.isnan(ck)
        te = (open_frac > 0) & has_c & (k == fill_k + hold - 1)
        close_out(te, ck, "time", k)
        last_close = np.where(has_c & (status == FILLED), ck, last_close)
        mtm[:, k] = np.where(status == FILLED, realised + open_frac * (last_close - fill), np.nan)

    rest = open_frac > 0                                # ran out of bars (missing data / end of history)
    lastk = np.where(rest, K - 1, exit_k)
    close_out(rest, last_close, "time", K - 1)
    exit_k = lastk
    reason[status == CANCELLED] = "cancelled"
    reason[status == UNFILLED] = "unfilled"
    f = status == FILLED
    return {"status": status, "fill": np.where(f, fill, np.nan), "gross": np.where(f, realised, np.nan),
            "exit_avg": np.where(f, exit_value, np.nan), "exit_reason": reason, "days_held": days,
            "fill_bar": np.where(f, fill_k, -1), "exit_bar": np.where(f, exit_k, -1),
            "hit_sl": hit_sl, "hit_t1": hit_t1, "hit_t2": hit_t2, "reach_t2": reach_t2, "sell_orders": np.maximum(sells, 1), "mtm": mtm}
