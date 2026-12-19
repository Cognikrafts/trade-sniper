"""CPR feature engine (FR-CPR-01..06, Appendix A).

Every level of period p is computed from period p-1's High, Low and Close only (FR-CPR-01). Daily, weekly and
monthly periods are supported (FR-CPR-02); the features of period p are copied to each day of p.
Columns ending in _eod are known only after the bar closes; everything else is known before the open.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

POSITIONS = ["below", "inside", "above"]
RELATIONS = ["higher", "lower", "overlap", "inside", "outside"]


def levels_from_hlc(h, l, c) -> dict:
    """Appendix A. Accepts scalars or arrays of the previous period's High, Low, Close."""
    h, l, c = (np.asarray(x, dtype=float) for x in (h, l, c))
    p = (h + l + c) / 3
    bc = (h + l) / 2
    tc = 2 * p - bc
    bc, tc = np.minimum(bc, tc), np.maximum(bc, tc)          # if TC < BC, swap them
    rng = h - l
    return {"pivot": p, "bc": bc, "tc": tc, "r1": 2 * p - l, "s1": 2 * p - h, "r2": p + rng, "s2": p - rng,
            "width_pct": np.abs(tc - bc) / p * 100}


def period_key(dates: pd.Series, timeframe: str) -> pd.Series:
    if timeframe == "daily":
        return dates
    if timeframe == "weekly":
        return dates.dt.to_period("W-FRI").dt.start_time
    if timeframe == "monthly":
        return dates.dt.to_period("M").dt.start_time
    raise ValueError(timeframe)


def relation(tc, bc, ptc, pbc) -> np.ndarray:
    """Today's CPR [bc, tc] against the previous one [pbc, ptc] (FR-CPR-04)."""
    out = np.full(len(tc), "overlap", dtype=object)
    out[(bc >= pbc) & (tc <= ptc)] = "inside"
    out[(bc < pbc) & (tc > ptc)] = "outside"
    out[bc > ptc] = "higher"
    out[tc < pbc] = "lower"
    out[np.isnan(ptc)] = None
    return out


def position(c, tc, bc) -> np.ndarray:
    out = np.where(c > tc, "above", np.where(c < bc, "below", "inside")).astype(object)
    out[np.isnan(tc) | np.isnan(c)] = None
    return out


def _virgin_track(sym, tc, bc, hi, lo, prev_c, virgin, lookback):
    """Nearest untouched virgin CPR above / below the last close, as known before each period (FR-CPR-05).
    Returns distances in % of the last close (NaN when none)."""
    n = len(tc)
    above = np.full(n, np.nan)
    below = np.full(n, np.nan)
    starts = np.flatnonzero(np.r_[True, sym[1:] != sym[:-1]])
    ends = np.r_[starts[1:], n]
    for s, e in zip(starts, ends):
        live: list[tuple[int, float, float]] = []                    # (period index, bc, tc)
        for i in range(s, e):
            pc = prev_c[i]
            if live and pc == pc:
                ups = [b for _, b, t in live if b > pc]
                dns = [t for _, b, t in live if t < pc]
                if ups:
                    above[i] = (min(ups) / pc - 1) * 100
                if dns:
                    below[i] = (1 - max(dns) / pc) * 100
            # period i trades: drop virgins it touches, then add its own CPR if it stayed virgin
            live = [(j, b, t) for j, b, t in live if not (lo[i] <= t and hi[i] >= b) and i - j <= lookback]
            if virgin[i]:
                live.append((i, bc[i], tc[i]))
    return above, below


def features(df: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """Add CPR features to a daily panel sorted by symbol, date (adjusted prices)."""
    c = cfg["cpr"]
    tf = c["timeframe"]
    df = df.copy()
    df["period"] = period_key(df["date"], tf)
    per = (df.groupby(["symbol", "period"], sort=False)
             .agg(H=("adj_high", "max"), L=("adj_low", "min"), C=("adj_close", "last")).reset_index())
    g = per.groupby("symbol", sort=False)
    prev = {k: g[k].shift(1).values for k in ("H", "L", "C")}
    lv = levels_from_hlc(prev["H"], prev["L"], prev["C"])
    for k, v in lv.items():
        per[k] = v
    per["prev_high"], per["prev_low"], per["prev_close"] = prev["H"], prev["L"], prev["C"]
    per["width_rank"] = g["width_pct"].transform(
        lambda s: s.rolling(c["width_window"], min_periods=c["width_min_periods"]).rank(pct=True))
    per["width_class"] = np.where(per["width_rank"] < c["narrow_pct"], "narrow",
                                  np.where(per["width_rank"] > c["wide_pct"], "wide", "normal")).astype(object)
    per.loc[per["width_rank"].isna(), "width_class"] = None
    ptc, pbc = g["tc"].shift(1).values, g["bc"].shift(1).values
    per["relation"] = relation(per["tc"].values, per["bc"].values, ptc, pbc)
    # end-of-period facts (known after period p closes) and their decision-time versions (from period p-1)
    per["pos_eod"] = position(per["C"].values, per["tc"].values, per["bc"].values)
    per["virgin_eod"] = ((per["L"] > per["tc"]) | (per["H"] < per["bc"])) & per["tc"].notna()
    per["prev_pos"] = g["pos_eod"].shift(1)
    per["prev_virgin"] = g["virgin_eod"].shift(1).fillna(False).astype(bool)
    per["virgin_above_pct"], per["virgin_below_pct"] = _virgin_track(
        per["symbol"].astype(str).values, per["tc"].values, per["bc"].values, per["H"].values, per["L"].values,
        prev["C"], per["virgin_eod"].values, c["virgin_lookback"])
    keep = ["symbol", "period", *lv.keys(), "prev_high", "prev_low", "prev_close", "width_rank", "width_class",
            "relation", "prev_pos", "prev_virgin", "virgin_above_pct", "virgin_below_pct"]
    df = df.merge(per[keep], on=["symbol", "period"], how="left")
    # daily state at the bar's own close (the Markov layer's state for day D; known after D closes)
    df["pos_close_eod"] = position(df["adj_close"].values, df["tc"].values, df["bc"].values)
    return df


def atr(df: pd.DataFrame, n: int) -> pd.Series:
    """Wilder ATR on adjusted daily bars, as known before day D opens (uses bars up to D-1)."""
    g = df.groupby("symbol", sort=False)
    pc = g["adj_close"].shift(1)
    tr = pd.concat([df["adj_high"] - df["adj_low"], (df["adj_high"] - pc).abs(), (df["adj_low"] - pc).abs()],
                   axis=1).max(axis=1)
    a = tr.groupby(df["symbol"], sort=False).transform(lambda s: s.ewm(alpha=1 / n, min_periods=n, adjust=False).mean())
    return a.groupby(df["symbol"], sort=False).shift(1)
