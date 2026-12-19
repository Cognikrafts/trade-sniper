"""Market awareness: breadth and the Market Mood Score (FR-MKT-02..05).

Everything is a value per NSE session D, known before D's open:
- Overseas and FII series are aligned by first_india_session (FR-MKT-05); India VIX (no such column) from the next
  session. Bhavcopy breadth uses closes up to D-1.
- Changes are over the last L sessions, L = the CPR period's length (1 daily, 5 weekly), so a weekly decision looks
  at the past week. Thresholds are given per day and scaled by sqrt(L).

Signals, each +1 / 0 / -1 (FR-MKT-03), thresholds fixed in config before any result was seen:
  sp500     S&P 500 return             up = +1
  brent     Brent return               up = -1 (India imports oil)
  usd_inr   USD/INR return             up = -1 (rupee weaker)
  vix       India VIX log change       up = -1
  fii       FII net buying over L days, as a z-score vs the trailing year of L-day sums   up = +1
  breadth   % of index members up over L days   > hi = +1, < lo = -1
Mood = sum of signals; Risk-on >= risk_on, Risk-off <= risk_off (FR-MKT-04).
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from . import config as C
from . import data

SIGNALS = ["sp500", "brent", "usd_inr", "vix", "fii", "breadth"]


def lookback(cfg: dict) -> int:
    return {"daily": 1, "weekly": 5, "monthly": 21}[cfg["cpr"]["timeframe"]]


def breadth(feats: pd.DataFrame, cal: pd.DatetimeIndex, L: int) -> pd.DataFrame:
    """Per session D: % of point-in-time index members that rose over the L sessions to D-1, and % whose D-1 close
    was above their CPR's TC / below its BC (FR-MKT-02)."""
    f = feats[["symbol", "sess", "date", "adj_close", "member", "pos_close_eod"]].sort_values(["symbol", "sess"])
    g = f.groupby("symbol", sort=False)
    back = g["adj_close"].shift(L)
    gap = f["sess"] - g["sess"].shift(L)
    f = f.assign(up=np.where(back.notna() & gap.le(L + 2), (f["adj_close"] > back).astype(float), np.nan))
    m = f[f["member"]]
    per = m.groupby("date").agg(adv_pct=("up", "mean"),
                                above_tc_pct=("pos_close_eod", lambda s: s.eq("above").mean()),
                                below_bc_pct=("pos_close_eod", lambda s: s.eq("below").mean()),
                                n_members=("symbol", "size"))
    per = per.reindex(cal)
    out = per.shift(1)                                    # known at D: the close of D-1
    out.index.name = "date"
    return out.reset_index()


def _ret(s: pd.Series, L: int, log: bool = False) -> pd.Series:
    prev = s.shift(L)
    return np.log(s / prev) if log else s / prev - 1


def _score(x: pd.Series, thr: float, sign: int) -> pd.Series:
    out = pd.Series(0.0, index=x.index)
    out[x > thr] = sign
    out[x < -thr] = -sign
    out[x.isna()] = np.nan
    return out


def table(cfg: dict, feats: pd.DataFrame, cal: pd.DatetimeIndex) -> pd.DataFrame:
    """One row per session: raw inputs, the six signals, the mood score and its class."""
    mc = cfg["mood"]
    L = lookback(cfg)
    k = np.sqrt(L)
    t = pd.DataFrame({"date": cal})
    # aligned levels (each row = latest value available before D's open); returns over L sessions of the aligned
    # series, so stale (holiday-filled) values simply give a smaller move, never a future one
    sp = data.market_series(cfg, "global_indices/sp500.csv", ["close"], cal, "sp_")
    br = data.market_series(cfg, "investing/brent.csv", ["close"], cal, "br_")
    fx = data.market_series(cfg, "investing/usd_inr.csv", ["close"], cal, "fx_")
    vx = data.market_series(cfg, "india_vix/india_vix/india_vix.csv", ["close"], cal, "vix_")
    t["sp500_ret"] = _ret(sp["sp_close"], L).values
    t["brent_ret"] = _ret(br["br_close"], L).values
    t["usd_inr_ret"] = _ret(fx["fx_close"], L).values
    t["vix"] = vx["vix_close"].values
    t["vix_chg"] = _ret(vx["vix_close"], L, log=True).values
    # FII: L-day sums on FII's own dates, z-scored against the trailing year of such sums (past only), then aligned
    fi = pd.read_csv(C.path(cfg, "market") / "FII_DII/fii_dii_daily.csv", parse_dates=["date"]).sort_values("date")
    fi["sumL"] = fi["fii_net"].rolling(L).sum()
    roll = fi["sumL"].rolling(mc["fii_z_window"], min_periods=mc["fii_z_window"] // 2)
    fi["fii_z"] = (fi["sumL"] - roll.mean().shift(1)) / roll.std().shift(1)
    t["fii_z"] = data.align(fi[["date", "first_india_session", "fii_z"]], ["fii_z"], cal, "f_")["f_fii_z"].values
    b = breadth(feats, cal, L)
    t = t.merge(b, on="date", how="left")

    th = mc["thresholds"]
    t["s_sp500"] = _score(t["sp500_ret"], th["sp500_ret"] * k, +1)
    t["s_brent"] = _score(t["brent_ret"], th["brent_ret"] * k, -1)
    t["s_usd_inr"] = _score(t["usd_inr_ret"], th["usd_inr_ret"] * k, -1)
    t["s_vix"] = _score(t["vix_chg"], th["vix_chg"] * k, -1)
    t["s_fii"] = _score(t["fii_z"], th["fii_z"], +1)
    t["s_breadth"] = _score(t["adv_pct"] - 0.5, th["breadth_adv"] - 0.5, +1)
    sc = t[[f"s_{s}" for s in SIGNALS]]
    t["mood_n"] = sc.notna().sum(1)
    t["mood"] = sc.sum(1, min_count=1)
    t["mood_class"] = np.select([t["mood"] >= mc["risk_on"], t["mood"] <= mc["risk_off"]], ["risk_on", "risk_off"],
                                "neutral")
    t.loc[t["mood"].isna(), "mood_class"] = None
    return t
