"""Trade level engine (FR-LVL-01..06), long only.

Entry types (FR-ENT-01): tc = at TC; breakout = above the previous period's high (and not below TC).
SL = the tighter of (BC - buffer x ATR) and (Entry - k x ATR), but never closer than min_risk_atr x ATR.
T1 = R1, T2 = R2. Trades below the minimum R:R to T1 are rejected. Size from fixed risk per trade.
"""
from __future__ import annotations

import numpy as np
import pandas as pd


def compute(df: pd.DataFrame, cfg: dict, entry_type: str) -> pd.DataFrame:
    lv = cfg["levels"]
    a = df["atr"].values
    if entry_type == "tc":
        e = df["tc"].values
    elif entry_type == "breakout":
        e = np.maximum(df["prev_high"].values, df["tc"].values)
    else:
        raise ValueError(entry_type)
    sl = np.maximum(df["bc"].values - lv["sl_buffer_atr"] * a, e - lv["sl_atr_mult"] * a)
    sl = np.minimum(sl, e - lv["min_risk_atr"] * a)
    t1, t2 = df["r1"].values, df["r2"].values
    risk = e - sl
    with np.errstate(divide="ignore", invalid="ignore"):
        rr1, rr2 = (t1 - e) / risk, (t2 - e) / risk
    out = pd.DataFrame({"entry_type": entry_type, "entry": e, "sl": sl, "t1": t1, "t2": t2,
                        "rr_t1": rr1, "rr_t2": rr2}, index=df.index)
    out["levels_ok"] = (risk > 0) & (t1 > e) & (t2 >= t1) & np.isfinite(a) & (rr1 >= lv["min_rr_t1"])
    return out


def size(entry_adj, sl_adj, adj_factor, cfg: dict, mult=1.0):
    """Quantity from fixed risk (FR-LVL-06), capped at max_position_pct of capital; uses raw (traded) prices."""
    s = cfg["sizing"]
    cap = s["capital"]
    raw_e = np.asarray(entry_adj) / np.asarray(adj_factor)
    raw_risk = (np.asarray(entry_adj) - np.asarray(sl_adj)) / np.asarray(adj_factor)
    with np.errstate(divide="ignore", invalid="ignore"):
        q_risk = cap * s["risk_pct"] / 100 * np.asarray(mult) / raw_risk
        q_cap = cap * s["max_position_pct"] / 100 / raw_e
    q = np.floor(np.nan_to_num(np.minimum(q_risk, q_cap), nan=0.0, posinf=0.0))
    return q, raw_e, raw_risk
