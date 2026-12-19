"""Entry research: which entry / stop / target / timeframe designs have an edge before choosing one?

Runs a grid of trade designs through the same simulator and cost model on the research years only:
Y1-Y5 (fold 1's training years) to compare, Y6 as a one-look check. Y7-Y9 (fold tests) and Y10 are not read.

Designs (all long, all within the spec's level rules unless marked):
  entry   tc        limit/stop at TC (current)
          open      market on the decision session's open, only when it opens at or above TC (FR-LVL-01 "at or
                    above TC"; sizing uses that open)
          breakout  stop above the previous period's high
          open_any  market on open with no CPR condition: the baseline that shows what CPR adds
  stop    bc        current rule: BC - buffer or the ATR stop, whichever is tighter, at least min_risk_atr
          atr k     entry - k x daily ATR
  target  r1 | r1r2 (half at R1, rest to R2, stop to entry) | r2 | none (time exit)
Every design is reported for all setups and for Variant A's CPR filter (relation higher/inside, narrow, close
above TC).
"""
from __future__ import annotations

import itertools
import logging
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from . import sim, validate as V

log = logging.getLogger(__name__)

TF = {"weekly": {"window": 5, "hold": 5, "k": [None, 1.0, 1.5, 2.25, 3.0]},
      "monthly": {"window": 5, "hold": 20, "k": [None, 2.0, 3.0, 4.5, 6.0]}}
ENTRIES = ["tc", "open", "breakout", "open_any"]
TARGETS = ["r1", "r1r2", "r2", "none"]


def _bars(df: pd.DataFrame, rows: np.ndarray, K: int) -> tuple[np.ndarray, ...]:
    """(len(rows), K) O/H/L/C from each row's bar on; df sorted by symbol, sess with a 0..n-1 index."""
    sym, ses = df["symbol"].values, df["sess"].values
    n = len(df)
    out = []
    for col in ("adj_open", "adj_high", "adj_low", "adj_close"):
        v = df[col].values
        m = np.full((len(rows), K), np.nan)
        for k in range(K):
            j = np.minimum(rows + k, n - 1)
            ok = (rows + k < n) & (sym[j] == sym[rows]) & (ses[j] - ses[rows] == k)
            m[:, k] = np.where(ok, v[j], np.nan)
        out.append(m)
    return tuple(out)


def _levels(d: pd.DataFrame, O0: np.ndarray, entry: str, k: float | None, target: str, cfg: dict):
    lv = cfg["levels"]
    a = d["atr"].values
    tc, bc = d["tc"].values, d["bc"].values
    if entry == "tc":
        e = tc.copy()
    elif entry == "breakout":
        e = np.maximum(d["prev_high"].values, tc)
    else:
        e = O0.copy()
    if k is None:
        sl = np.maximum(bc - lv["sl_buffer_atr"] * a, e - lv["sl_atr_mult"] * a)
        sl = np.minimum(sl, e - lv["min_risk_atr"] * a)
    else:
        sl = e - k * a
    r1, r2 = d["r1"].values, d["r2"].values
    t1, t2, f1 = {"r1": (r1, r1, 1.0), "r1r2": (r1, r2, 0.5), "r2": (r2, r2, 1.0),
                  "none": (np.full(len(d), np.inf), np.full(len(d), np.inf), 1.0)}[target]
    risk = e - sl
    with np.errstate(divide="ignore", invalid="ignore"):
        rr = (t1 - e) / risk
    ok = (risk > 0) & np.isfinite(a) & np.isfinite(e)
    if target != "none":
        ok &= (t1 > e) & (rr >= lv["min_rr_t1"])
    if entry == "open":
        ok &= O0 >= tc
    return e, sl, t1, t2, f1, rr, ok


def run(cfg_base: dict, overlays: dict[str, dict], years=(1, 2, 3, 4, 5, 6)) -> pd.DataFrame:
    if any(y >= 7 for y in years):
        raise V.HoldoutError("entry research reads Y1-Y6 only")
    rows_out = []
    for tf, ov in overlays.items():
        cfg = C.merge(cfg_base, ov)
        t0 = time.time()
        feats = B.features(cfg)
        df = feats.sort_values(["symbol", "sess"]).reset_index(drop=True)
        dmask = df["tradable"].values & df["tc"].notna().values & B.decision_day(df, cfg)
        yr = C.year_of(cfg, df["date"]).values
        rows = np.flatnonzero(dmask & np.isin(yr, years))
        p = TF[tf]
        K = p["window"] + p["hold"] - 1
        O, H, L, Cl = _bars(df, rows, K)
        d = df.iloc[rows].reset_index(drop=True)
        a_mask = V.a_rules(d.assign(entry_type="tc"), cfg)[0]
        yd = yr[rows]
        for entry, k, target in itertools.product(ENTRIES, p["k"], TARGETS):
            if entry == "open_any" and (k is None or target != "none"):
                continue                       # baseline: market on open, ATR stop, time exit
            e, sl, t1, t2, f1, rr, ok = _levels(d, O[:, 0], entry, k, target, cfg)
            win = 1 if entry in ("open", "open_any") else p["window"]
            idx = np.flatnonzero(ok)
            if not len(idx):
                continue
            kind = np.full(len(idx), "breakout" if entry == "breakout" else "tc")
            r = sim.simulate(e[idx], sl[idx], t1[idx], t2[idx], kind, O[idx, :win + p["hold"] - 1],
                             H[idx, :win + p["hold"] - 1], L[idx, :win + p["hold"] - 1],
                             Cl[idx, :win + p["hold"] - 1], t1_fraction=f1, cancel_on_gap=True, window=win,
                             hold=p["hold"])
            sub = d.iloc[idx][["date", "symbol", "sess", "adj_factor"]].reset_index(drop=True)
            sub["entry"], sub["sl"] = e[idx], sl[idx]
            for c in ("status", "fill", "gross", "exit_avg", "exit_reason", "days_held", "sell_orders",
                      "fill_bar", "exit_bar"):
                sub[c] = r[c]
            for j in range(r["mtm"].shape[1]):
                sub[f"mtm{j}"] = r["mtm"][:, j]
            fin = B.finish(sub, cfg)
            fin["A"] = a_mask[idx]
            fin["year"] = yd[idx]
            fin["rr"] = rr[idx]
            for scope in ("all", "A"):
                s = fin if scope == "all" else fin[fin["A"]]
                for grp, ys in (("Y1-5", range(1, 6)), ("Y6", [6])):
                    g = s[s["year"].isin(list(ys)) & s["traded"]]
                    if len(g) < 30:
                        continue
                    by_y = g.groupby("year")["R_net"].mean()
                    rows_out.append({
                        "tf": tf, "entry": entry, "stop": "bc" if k is None else f"{k:g}atr", "target": target,
                        "scope": scope, "years": grp, "setups": int(s["year"].isin(list(ys)).sum()),
                        "fills": len(g), "fill_rate": len(g) / max(1, int(s["year"].isin(list(ys)).sum())),
                        "risk_pct": float((100 * (g["entry"] - g["sl"]) / g["entry"]).mean()),
                        "t1_rate": float(g["exit_reason"].eq("t1").mean()),
                        "sl_rate": float(g["exit_reason"].eq("sl").mean()),
                        "days": float(g["days_held"].mean()),
                        "R_gross": float(g["R_gross"].mean()), "cost_R": float((g["R_gross"] - g["R_net"]).mean()),
                        "R_net": float(g["R_net"].mean()),
                        "t_stat": float(g["R_net"].mean() / g["R_net"].std() * np.sqrt(len(g))),
                        "worst_year_R": float(by_y.min()), "years_positive": int((by_y > 0).sum()),
                        "ret_pct_per_trade": float(100 * (g["pnl"] - g["cost"]).sum() / (g["qty"] * g["fill"] / g["adj_factor"]).sum()),
                    })
        log.info("%s: %d decision rows, done in %ds", tf, len(rows), time.time() - t0)
    return pd.DataFrame(rows_out)
