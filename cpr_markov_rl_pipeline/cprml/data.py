"""Data panel (FR-DAT, DQ-01..06).

Reads the adjusted bars built by steps/price_adjust.py (both bhavcopy layouts are already mapped to one schema there,
DQ-01/03), caches them as parquet, and builds the trading panel: Nifty 500 members only (point-in-time, DR-02/04),
with sector, liquidity and the session calendar. Market series are aligned on their first_india_session column
(FR-MKT-05): a value is usable on session D only when first_india_session <= D.
"""
from __future__ import annotations

import glob
import logging

import numpy as np
import pandas as pd

from . import config as C

log = logging.getLogger(__name__)

PRICE_COLS = ["date", "symbol", "series", "close", "volume", "value", "adj_factor",
              "adj_open", "adj_high", "adj_low", "adj_close", "ret"]


def prices(cfg: dict, refresh: bool = False) -> pd.DataFrame:
    """All adjusted EQ+BE bars, every symbol (breadth needs all of them). Cached as parquet."""
    out = C.path(cfg, "model_dir") / "prices.parquet"
    files = sorted(glob.glob(str(C.ROOT / cfg["paths"]["prices_glob"])))
    if not files:
        raise FileNotFoundError(cfg["paths"]["prices_glob"])
    newest = max(pd.Timestamp.fromtimestamp(p.stat().st_mtime) for p in map(C.Path, files))
    if out.exists() and not refresh and pd.Timestamp.fromtimestamp(out.stat().st_mtime) > newest:
        return pd.read_parquet(out)
    log.info("reading %d price files", len(files))
    df = pd.concat([pd.read_csv(f, usecols=PRICE_COLS, parse_dates=["date"]) for f in files], ignore_index=True)
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    for c in ["series", "symbol"]:
        df[c] = df[c].astype("category")
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(out, index=False)
    return df


def sessions(px: pd.DataFrame) -> pd.DatetimeIndex:
    return pd.DatetimeIndex(np.sort(px["date"].unique()))


def calendar(cfg: dict) -> pd.DatetimeIndex:
    """Every NSE session in the price data; the panel's sess column indexes it."""
    return sessions(pd.read_parquet(C.path(cfg, "model_dir") / "prices.parquet", columns=["date"]))


def members(cfg: dict) -> pd.DataFrame:
    m = pd.read_csv(C.ROOT / cfg["paths"]["members"], parse_dates=["from_date", "to_date"])
    m["to_date"] = m["to_date"].fillna(pd.Timestamp("2100-01-01"))
    return m


def member_mask(df: pd.DataFrame, m: pd.DataFrame) -> np.ndarray:
    """True where (symbol, date) falls inside one of the symbol's membership spans (inclusive)."""
    mask = np.zeros(len(df), dtype=bool)
    sym = df["symbol"].astype(str).values
    dates = df["date"].values
    idx = pd.Series(np.arange(len(df))).groupby(sym).indices
    for r in m.itertuples(index=False):
        rows = idx.get(r.symbol)
        if rows is None or len(rows) == 0:
            continue
        d = dates[rows]
        mask[rows[(d >= np.datetime64(r.from_date)) & (d <= np.datetime64(r.to_date))]] = True
    return mask


def panel(cfg: dict, refresh: bool = False) -> pd.DataFrame:
    """Bars of every symbol that was ever a Nifty 500 member, with:
    member (point-in-time), sector, sess (session number), bar_gap (sessions since the stock's previous bar),
    turnover_cr (20-session median raw traded value up to D-1), tradable (EQ, member, liquid, no gap)."""
    out = C.path(cfg, "model_dir") / "panel_base.parquet"
    px = prices(cfg, refresh)
    if out.exists() and not refresh and out.stat().st_mtime > (C.path(cfg, "model_dir") / "prices.parquet").stat().st_mtime:
        return pd.read_parquet(out)
    m = members(cfg)
    df = px[px["symbol"].isin(set(m["symbol"]))].copy()
    df["symbol"] = df["symbol"].astype(str)
    df = df.sort_values(["symbol", "date"]).reset_index(drop=True)
    cal = sessions(px)
    df["sess"] = cal.searchsorted(df["date"].values)
    g = df.groupby("symbol", sort=False)
    df["bar_gap"] = df["sess"] - g["sess"].shift(1)
    df["member"] = member_mask(df, m)
    sector = m.sort_values("from_date").groupby("symbol")["sector"].last()
    df["sector"] = df["symbol"].map(sector).fillna("Unknown")
    df["turnover_cr"] = g["value"].transform(lambda v: v.shift(1).rolling(20, min_periods=10).median()) / 1e7
    d = cfg["data"]
    df["tradable"] = (df["series"].astype(str).isin(d["trade_series"]) & df["member"]
                      & (df["turnover_cr"] >= d["min_turnover_cr"]) & (df["bar_gap"] <= d["max_bar_gap_sessions"]))
    df.to_parquet(out, index=False)
    log.info("panel: %d rows, %d symbols, %d tradable rows", len(df), df["symbol"].nunique(), int(df["tradable"].sum()))
    return df


def market_series(cfg: dict, rel: str, cols: list[str], cal: pd.DatetimeIndex, prefix: str) -> pd.DataFrame:
    """A market file aligned to NSE sessions by first_india_session (FR-MKT-05): for each session D, the latest row
    whose first_india_session <= D. Files without first_india_session are Indian (usable from the next session)."""
    f = pd.read_csv(C.path(cfg, "market") / rel, parse_dates=["date"])
    return align(f, cols, cal, prefix)


def align(f: pd.DataFrame, cols: list[str], cal: pd.DatetimeIndex, prefix: str) -> pd.DataFrame:
    """market_series on a frame already loaded (date [+ first_india_session] + cols)."""
    f = f.copy()
    if "first_india_session" in f:
        f["avail"] = pd.to_datetime(f["first_india_session"])
    else:
        nxt = cal.searchsorted(f["date"].values, side="right")
        ok = nxt < len(cal)
        f = f[ok].copy()
        f["avail"] = cal[nxt[ok]]
    f = f.sort_values("avail").drop_duplicates("avail", keep="last")
    s = pd.DataFrame({"date": cal})
    s = pd.merge_asof(s, f[["avail", "date"] + cols].rename(columns={"date": "src_date"}),
                      left_on="date", right_on="avail", direction="backward")
    return s.drop(columns="avail").rename(columns={c: f"{prefix}{c}" for c in cols + ["src_date"]})
