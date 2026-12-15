"""
The 7 NSE attention lists rebuilt from the bhavcopy, for days when the NSE website could not be scraped
(NSE answers HTTP 403 to cloud IPs, so on the VM the pages fail while nsearchives bhavcopy still downloads).

Used by build_universe.py for every list whose page file is missing. Each list is also written to
market_data/<date>/bhav_lists/<list>.csv so it can be checked.

Rules (EQ/BE stocks that traded on the day, prices split/bonus-adjusted with history_metrics.adjust):
  gainers / losers   top / bottom N by % change vs the previous close among Nifty 500 stocks
                     (reference/ind_nifty500list.csv, like NSE's page; without it: turnover >= min_turnover_cr)
  volume_gainers     volume >= vol_mult x the average of the previous 5 sessions, turnover >= min_turnover_cr
  upper_band         the day's high at a 5/10/20 % band over the previous close (also 2 % for BE), to within
                     -0.03/+0.01 point. NSE's list counts intraday touches; the band itself is not in the
                     bhavcopy, so a wider-band stock whose high was exactly +5/+10 % is also counted
                     (2026-12-11: 40 flagged, 26 of NSE's 34 EQ/BE hitters)
  52w_high / 52w_low today's high / low beyond every high / low of the previous 251 sessions (>= 200 of history)
  most_active        top N by traded value
NSE's own pages differ a little (their gainers page covers several segments; 52-week uses intraday ticks),
so attention counts from these lists are close to, not the same as, the scraped ones.
"""
import logging
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import history_metrics as HM  # noqa: E402  (cached bhavcopy panel + split/bonus adjustment)

log = logging.getLogger("bhav_lists")

DEFAULTS = {"top_n": 20, "volume_n": 25, "most_active_n": 30, "vol_mult": 2.0, "min_turnover_cr": 5.0}
BANDS = (2.0, 5.0, 10.0, 20.0)
EQ_BANDS = (5.0, 10.0, 20.0)  # a 2 % band is for BE / surveillance names; for EQ +2 % is just a normal day
BAND_TOL = (-0.03, 0.01)
LOOKBACK = 252            # sessions read: today + 251 before it
MIN_HIST = 200            # sessions of history needed for a 52-week high / low


def derive(day: str, root: Path = Path("market_data"), **opts) -> dict:
    """{list name: DataFrame(symbol, name, pct_change, turnover_crore, rule)}; {} if the day's bhavcopy is missing."""
    o = {**DEFAULTS, **{k: v for k, v in opts.items() if v is not None}}
    ymd = day.replace("-", "")
    if not (root / "bhavcopy" / "nse" / f"BhavCopy_NSE_CM_{ymd}.csv").exists():
        log.warning("no NSE bhavcopy for %s -> cannot build lists from it", day)
        return {}
    panel = HM.load_panel(day, LOOKBACK)
    W = {c: panel.pivot(index="date", columns="symbol", values=c).sort_index()
         for c in ("open", "high", "low", "close", "prev", "volume", "value")}
    if W["close"].index[-1] != pd.Timestamp(day):
        log.warning("bhavcopy panel ends %s, not %s -> no lists", W["close"].index[-1].date(), day)
        return {}
    mult, _, _ = HM.adjust({c: W[c] for c in ("open", "close", "prev")})
    hi, lo = W["high"] * mult, W["low"] * mult

    last = panel[panel["date"] == pd.Timestamp(day)].set_index("symbol")
    t = pd.DataFrame({"series": last["series"].str.strip(), "close": W["close"].iloc[-1], "high": W["high"].iloc[-1], "prev": W["prev"].iloc[-1],
                      "volume": W["volume"].iloc[-1], "turnover_cr": W["value"].iloc[-1] / 1e7})
    t = t[t["close"] > 0].dropna(subset=["close"])
    t["pct_change"] = (t["close"] / t["prev"].where(t["prev"] > 0) - 1) * 100
    t["high_pct"] = (t["high"] / t["prev"].where(t["prev"] > 0) - 1) * 100
    n500 = _index_members(root / "reference" / "ind_nifty500list.csv")
    liquid = t[t.index.isin(n500)] if n500 else t[t["turnover_cr"] >= o["min_turnover_cr"]]

    avg5 = W["volume"].iloc[-6:-1].mean()
    t["vol_ratio"] = t["volume"] / avg5.reindex(t.index).where(lambda s: s > 0)
    hist = W["close"].iloc[:-1].notna().sum()
    prev_hi, prev_lo = hi.iloc[:-1].max(), lo.iloc[:-1].min()
    enough = hist.reindex(t.index).fillna(0) >= MIN_HIST
    today_hi, today_lo = hi.iloc[-1].reindex(t.index), lo.iloc[-1].reindex(t.index)

    near_band = pd.Series(False, index=t.index)
    for b in BANDS:
        hit = (t["high_pct"] >= b + BAND_TOL[0]) & (t["high_pct"] <= b + BAND_TOL[1])
        near_band |= hit if b in EQ_BANDS else hit & (t["series"] == "BE")
    lists = {
        "gainers": (liquid[liquid["pct_change"] > 0].nlargest(o["top_n"], "pct_change"), "top % change"),
        "losers": (liquid[liquid["pct_change"] < 0].nsmallest(o["top_n"], "pct_change"), "bottom % change"),
        "volume_gainers": (t[(t["vol_ratio"] >= o["vol_mult"]) & (t["turnover_cr"] >= o["min_turnover_cr"])]
                           .nlargest(o["volume_n"], "vol_ratio"), f"volume >= {o['vol_mult']}x 5-day avg"),
        "upper_band": (t[near_band], "high touched ~2/5/10/20 % band"),
        "52w_high": (t[enough & (today_hi > prev_hi.reindex(t.index))], "new 52-week high"),
        "52w_low": (t[enough & (today_lo < prev_lo.reindex(t.index))], "new 52-week low"),
        "most_active": (t.nlargest(o["most_active_n"], "turnover_cr"), "top traded value"),
    }
    names = _names(root, ymd)
    out = {}
    for k, (df, rule) in lists.items():
        d = df.reset_index().rename(columns={"index": "symbol"})[["symbol", "pct_change", "turnover_cr"]].rename(columns={"turnover_cr": "turnover_crore"})
        d.insert(1, "name", d["symbol"].map(names).fillna(""))
        d["rule"] = rule
        out[k] = d.round({"pct_change": 2, "turnover_crore": 2})
    log.info("bhavcopy lists for %s: %s", day, {k: len(v) for k, v in out.items()})
    return out


def _index_members(p: Path) -> set:
    try:
        d = pd.read_csv(p, dtype=str)
        return set(d["Symbol"].str.strip().str.upper())
    except (ValueError, OSError, KeyError):
        return set()


def _names(root: Path, ymd: str) -> dict:
    p = root / "bhavcopy" / "nse" / f"BhavCopy_NSE_CM_{ymd}.csv"
    try:
        d = pd.read_csv(p, usecols=["TckrSymb", "FinInstrmNm"], dtype=str)
        return dict(zip(d["TckrSymb"].str.strip().str.upper(), d["FinInstrmNm"].str.strip()))
    except (ValueError, OSError):
        return {}


def write(lists: dict, day_dir: Path) -> None:
    d = day_dir / "bhav_lists"
    d.mkdir(parents=True, exist_ok=True)
    for k, df in lists.items():
        df.to_csv(d / f"{k}.csv", index=False)
