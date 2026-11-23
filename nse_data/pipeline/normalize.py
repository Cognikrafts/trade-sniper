"""Point-in-time views, basis selection, Q4 derivation and TTM."""
from __future__ import annotations
from datetime import date

import pandas as pd

from .timeutil import IST, previous_quarter_end

BASIS_RANK = {"consolidated": 0, "standalone": 1, "unknown": 2}


def load_facts(store) -> pd.DataFrame:
    return pd.read_sql_query("SELECT * FROM facts", store.conn)


def _ts(x) -> pd.Timestamp:
    t = pd.Timestamp(x)
    return (t.tz_localize(IST) if t.tzinfo is None else t).tz_convert("UTC")


def point_in_time(facts: pd.DataFrame, as_of) -> pd.DataFrame:
    """What was knowable at `as_of`: latest version per fact, one basis per company-period
    (consolidated preferred)."""
    if facts.empty:
        return facts
    df = facts.copy()
    df["usable_from"] = pd.to_datetime(df["usable_from"], utc=True)
    df = df[df["usable_from"] <= _ts(as_of)]
    if df.empty:
        return df
    df = df.sort_values(["usable_from", "version"]).groupby(
        ["symbol", "period_end", "basis", "concept", "period_type"], as_index=False).tail(1)
    df["_r"] = df["basis"].map(BASIS_RANK).fillna(9)
    best = df.groupby(["symbol", "period_end"])["_r"].transform("min")
    return df[df["_r"] == best].drop(columns="_r").reset_index(drop=True)


def quarterly(pit: pd.DataFrame, concept: str) -> pd.DataFrame:
    """Quarterly flow values; derives a missing Q4 = FY - 9-month YTD (taken from the Q3 filing)."""
    sub = pit[pit["concept"] == concept]
    if sub.empty:
        return pd.DataFrame(columns=["symbol", "period_end", "value", "derived"])
    piv = sub.pivot_table(index=["symbol", "period_end"], columns="period_type", values="value", aggfunc="last")
    out = []
    for (sym, pe), r in piv.iterrows():
        q = r.get("Q")
        if pd.notna(q):
            out.append((sym, pe, float(q), False))
            continue
        fy = r.get("FY")
        q3 = previous_quarter_end(date.fromisoformat(pe)).isoformat()
        ytd9 = piv.loc[(sym, q3), "YTD"] if "YTD" in piv.columns and (sym, q3) in piv.index else None
        if fy is not None and pd.notna(fy) and ytd9 is not None and pd.notna(ytd9):
            out.append((sym, pe, float(fy) - float(ytd9), True))
    return pd.DataFrame(out, columns=["symbol", "period_end", "value", "derived"])


def ttm(qdf: pd.DataFrame) -> pd.DataFrame:
    """Trailing-twelve-month sum; requires 4 consecutive quarters."""
    rows = []
    for sym, g in qdf.groupby("symbol"):
        vals = {date.fromisoformat(p): v for p, v in zip(g["period_end"], g["value"])}
        for pe in sorted(vals):
            chain, cur = [], pe
            for _ in range(4):
                if cur not in vals:
                    break
                chain.append(vals[cur])
                cur = previous_quarter_end(cur)
            if len(chain) == 4:
                rows.append((sym, pe.isoformat(), sum(chain)))
    return pd.DataFrame(rows, columns=["symbol", "period_end", "ttm"])
