"""
Multi-year metrics from the NSE bhavcopy history (+ Tapetide quarterly EPS for an own-history P/E).

Usage (run from the folder that contains market_data/):
    python history_metrics.py --date 2026-12-09
    python history_metrics.py --date 2026-12-09 --explain NESTLEIND      # show detected split/bonus adjustments

Input   market_data/bhavcopy/nse/BhavCopy_NSE_CM_<YYYYMMDD>.csv   (up to --date; ~3 years after the bootstrap)
        market_data/raw/tapetide/<day>/<SYMBOL>__fin_quarterly.json (optional, from fundamentals_fetch.py)
Output  market_data/<date>/history_metrics.csv   one row per NSE EQ/BE stock that traded on --date, hm_* columns
        market_data/<date>/market_regime.csv     one row per session: breadth + equal-weight market index
Cache   .pipeline/cache/nse_bhav_panel.pkl       parsed bhavcopy rows (rebuilt automatically when missing)

Split / bonus adjustment
    NSE does NOT adjust the previous-close field on an ex-date (checked: NESTLEIND 1:10 split, 05-Jan-2024,
    previous close 27,116 -> open 2,754). So adjustments are inferred: an opening gap below 0.7x or above 1.6x
    of the previous close that lands within ~10% of a standard ratio (1/2, 1/3, 1/4, 1/5, 1/10, 2/5, 2/3 ...)
    is treated as a split/bonus/consolidation and all earlier prices are multiplied by that ratio. Mild ratios
    (2/3, 3/5) need a closer match (3%). Big gaps that match no ratio are NOT adjusted; they are counted in
    hm_unexplained_gaps. Every adjustment is listed in hm_adjustments (date:factor) so it can be audited.

Metrics (hm_ prefix; sessions = NSE trading days, 21 ~ 1 month, 252 ~ 1 year)
  relative strength  hm_ret_3m/6m/12m_pct, hm_mom_12_1_pct (12-month return skipping the last month),
                     hm_rs_3m/6m/12m (0-100 percentile vs every NSE EQ/BE stock), hm_rs_rating (percentile of
                     0.4*r3 + 0.2*r6 + 0.2*r9 + 0.2*r12), hm_dist_52w_high_pct
  risk               hm_maxdd_1y_pct, hm_maxdd_3y_pct, hm_vol_60d_pct, hm_vol_1y_pct, hm_downside_vol_1y_pct,
                     hm_beta_1y (vs an equal-weight index of liquid NSE stocks)
  liquidity          hm_turnover_med_60d_cr, hm_turnover_med_1y_cr, hm_turnover_trend (20d avg / 250d avg), hm_trade_days_share_1y,
                     hm_circuit_days_1y (open = high = low = close), hm_hist_sessions, hm_first_date
  own-history P/E    hm_pe_now, hm_pe_median_hist, hm_pe_percentile_hist (0 = cheapest it has been),
                     hm_pe_vs_median_pct (+ = cheaper than its own median), hm_pe_hist_days
                     Price / trailing-4-quarter EPS, using only quarters published (available_from) by each day.
"""
import argparse
import json
import logging
import math
import pickle
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path("market_data")
CACHE = Path(".pipeline") / "cache" / "nse_bhav_panel.pkl"
SERIES = ("EQ", "BE")
COLS = {"TckrSymb": "symbol", "SctySrs": "series", "ISIN": "isin", "OpnPric": "open", "HghPric": "high",
        "LwPric": "low", "ClsPric": "close", "PrvsClsgPric": "prev", "TtlTradgVol": "volume", "TtlTrfVal": "value"}
FACTORS = sorted({1 / 2, 1 / 3, 1 / 4, 1 / 5, 1 / 6, 1 / 8, 1 / 10, 1 / 20, 1 / 25, 1 / 50, 1 / 100, 2 / 5, 3 / 5,
                  2 / 3, 2.0, 3.0, 4.0, 5.0, 10.0, 20.0})
MILD = {2 / 3, 3 / 5}
TOL, TOL_MILD = math.log(1.10), math.log(1.03)
Y1, M1 = 252, 21

log = logging.getLogger("history")


# =============================================================== 1. load the bhavcopy panel (cached)
def read_one(p: Path) -> pd.DataFrame:
    d = pd.read_csv(p, usecols=lambda c: c in COLS, dtype=str).rename(columns=COLS)
    d = d[d["series"].str.strip().isin(SERIES)].copy()
    for c in ("open", "high", "low", "close", "prev", "volume", "value"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    d["symbol"] = d["symbol"].str.strip().str.upper()
    d["_eq"] = (d["series"].str.strip() == "EQ").astype(int)
    d = d.sort_values(["symbol", "_eq", "value"], ascending=[True, False, False]).drop_duplicates("symbol")
    d["date"] = pd.Timestamp(re.search(r"(\d{8})", p.name).group(1))
    return d.drop(columns="_eq")


def load_panel(day: str, max_sessions: int) -> pd.DataFrame:
    ymd = day.replace("-", "")
    files = sorted(p for p in (ROOT / "bhavcopy" / "nse").glob("BhavCopy_NSE_CM_*.csv")
                   if re.search(r"(\d{8})", p.name).group(1) <= ymd)[-max_sessions:]
    if not files:
        sys.exit("No NSE bhavcopy files found under market_data/bhavcopy/nse/")
    cache = {}
    if CACHE.exists():
        try:
            cache = pickle.loads(CACHE.read_bytes())
        except Exception:                                     # corrupt / other pandas version: rebuild
            cache = {}
    frames, new = [], 0
    for p in files:
        st = p.stat()
        key = (st.st_size, int(st.st_mtime))
        hit = cache.get(p.name)
        if hit is None or hit[0] != key:
            hit = (key, read_one(p))
            cache[p.name] = hit
            new += 1
        frames.append(hit[1])
    if new:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        keep = {p.name for p in files}
        CACHE.write_bytes(pickle.dumps({k: v for k, v in cache.items() if k in keep}))
    log.info("bhavcopy panel: %d sessions (%s -> %s), %d parsed now, %d from cache",
             len(files), files[0].name[16:24], files[-1].name[16:24], new, len(files) - new)
    return pd.concat(frames, ignore_index=True)


# =============================================================== 2. split / bonus adjustment
def snap(r: float):
    if not (r > 0) or 0.7 <= r <= 1.6:
        return None
    f = min(FACTORS, key=lambda x: abs(math.log(r / x)))
    return f if abs(math.log(r / f)) < (TOL_MILD if f in MILD else TOL) else None


def adjust(W: dict) -> tuple[pd.DataFrame, dict, pd.Series]:
    """Returns (price multiplier matrix, {symbol: [(date, factor)]}, unexplained gap counts)."""
    O, P, C = W["open"], W["prev"], W["close"]
    ratio = (O.where(O > 0) / P.where(P > 0)).fillna(C.where(C > 0) / P.where(P > 0))
    big = (ratio < 0.7) | (ratio > 1.6)
    F = pd.DataFrame(1.0, index=ratio.index, columns=ratio.columns)
    events, unexplained = {}, pd.Series(0, index=ratio.columns)
    for (dt, sym), r in ratio.where(big).stack().dropna().items():
        f = snap(r)
        if f is None:
            unexplained[sym] += 1
            continue
        F.at[dt, sym] = f
        events.setdefault(sym, []).append((dt, f))
    # multiplier for day t = product of factors of events strictly after t
    mult = F.iloc[::-1].cumprod().iloc[::-1].shift(-1).fillna(1.0)
    return mult, events, unexplained


# =============================================================== 3. metrics
def pct_rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True) * 100


def ret(A: pd.DataFrame, back: int, skip: int = 0) -> pd.Series:
    if len(A) <= back:
        return pd.Series(np.nan, index=A.columns)
    return (A.iloc[-1 - skip] / A.iloc[-1 - back] - 1) * 100


def max_dd(A: pd.DataFrame) -> pd.Series:
    return ((A / A.cummax()).min() - 1) * 100


def history_metrics(panel: pd.DataFrame, day: str):
    W = {c: panel.pivot(index="date", columns="symbol", values=c).sort_index() for c in
         ("open", "high", "low", "close", "prev", "volume", "value")}
    dates = W["close"].index
    today = pd.Timestamp(day)
    if dates[-1] != today:
        sys.exit(f"No NSE bhavcopy for {day} (newest is {dates[-1].date()}). Run bhavcopy_downloader.py first.")
    mult, events, unexplained = adjust(W)
    A = W["close"] * mult                                       # adjusted close (NaN = not traded)
    H = W["high"] * mult
    Af = A.ffill(limit=5)
    R = A.pct_change(fill_method=None)
    V = W["value"] / 1e7                                         # Rs crore

    alive = W["close"].loc[today].dropna().index                 # traded today
    m = pd.DataFrame(index=alive)
    m.index.name = "symbol"

    # ---- relative strength
    r3, r6, r9, r12 = (ret(Af, n)[alive] for n in (63, 126, 189, Y1))
    m["hm_ret_3m_pct"], m["hm_ret_6m_pct"], m["hm_ret_12m_pct"] = r3, r6, r12
    m["hm_mom_12_1_pct"] = ret(Af, Y1, skip=M1)[alive]
    m["hm_rs_3m"], m["hm_rs_6m"], m["hm_rs_12m"] = pct_rank(r3), pct_rank(r6), pct_rank(r12)
    parts = pd.concat({"a": r3 * 0.4, "b": r6 * 0.2, "c": r9 * 0.2, "d": r12 * 0.2}, axis=1)
    wts = pd.concat({"a": r3.notna() * 0.4, "b": r6.notna() * 0.2, "c": r9.notna() * 0.2,
                     "d": r12.notna() * 0.2}, axis=1)
    combo = parts.sum(axis=1, min_count=1) / wts.sum(axis=1).replace(0, np.nan)
    combo[r6.isna()] = np.nan                                    # need at least 6 months of history
    m["hm_rs_rating"] = pct_rank(combo)
    m["hm_dist_52w_high_pct"] = ((Af.iloc[-1] / H.tail(Y1).max() - 1) * 100)[alive]

    # ---- risk
    last1y = A.tail(Y1)
    m["hm_maxdd_1y_pct"] = max_dd(last1y.ffill())[alive]
    m["hm_maxdd_3y_pct"] = max_dd(A.ffill())[alive]
    r1y = R.tail(Y1)
    n_obs = r1y.notna().sum()
    m["hm_vol_1y_pct"] = (r1y.std() * math.sqrt(252) * 100).where(n_obs >= 120)[alive]
    m["hm_downside_vol_1y_pct"] = (np.sqrt((r1y.clip(upper=0) ** 2).mean()) * math.sqrt(252) * 100).where(n_obs >= 120)[alive]
    r60 = R.tail(60)
    m["hm_vol_60d_pct"] = (r60.std() * math.sqrt(252) * 100).where(r60.notna().sum() >= 40)[alive]
    liquid = V >= 1.0
    mkt = R.clip(-0.2, 0.2).where(liquid).mean(axis=1)           # equal-weight index of liquid stocks
    mk = mkt.tail(Y1)
    cov = r1y.sub(r1y.mean()).mul(mk - mk.mean(), axis=0)
    both = r1y.notna() & mk.notna().values[:, None]
    beta = (cov.where(both).sum() / (both.sum() - 1)) / mk.var()
    m["hm_beta_1y"] = beta.where(both.sum() >= 120)[alive]

    # ---- liquidity quality
    v1y = V.tail(Y1)
    m["hm_turnover_med_1y_cr"] = v1y.median()[alive]
    m["hm_turnover_med_60d_cr"] = V.tail(60).median()[alive]
    m["hm_turnover_trend"] = (V.tail(20).mean() / V.tail(250).mean())[alive]
    first = W["close"].notna().idxmax()
    since = pd.Series({s: int((v1y.index >= first[s]).sum()) for s in alive})
    m["hm_trade_days_share_1y"] = (W["close"].tail(Y1).notna().sum()[alive] / since.replace(0, np.nan))
    o, h, l_, c = (W[k].tail(Y1) for k in ("open", "high", "low", "close"))
    locked = (o == h) & (h == l_) & (l_ == c) & (W["volume"].tail(Y1) > 0)
    m["hm_circuit_days_1y"] = locked.sum()[alive]
    m["hm_hist_sessions"] = W["close"].notna().sum()[alive]
    m["hm_first_date"] = first[alive].dt.strftime("%Y-%m-%d")
    m["hm_unexplained_gaps"] = unexplained[alive]
    m["hm_adjustments"] = [";".join(f"{d:%Y-%m-%d}:{f:g}" for d, f in events.get(s, [])) for s in alive]

    # ---- market regime (one row per session)
    sma50, sma200 = Af.rolling(50, min_periods=50).mean(), Af.rolling(200, min_periods=200).mean()
    regime = pd.DataFrame({
        "pct_above_50dma": ((Af > sma50).sum(axis=1) / sma50.notna().sum(axis=1) * 100).round(1),
        "pct_above_200dma": ((Af > sma200).sum(axis=1) / sma200.notna().sum(axis=1) * 100).round(1),
        "advances": (R > 0).sum(axis=1), "declines": (R < 0).sum(axis=1),
        "ew_index": (1 + mkt.fillna(0)).cumprod().mul(100).round(2),
        "stocks_traded": W["close"].notna().sum(axis=1),
    })
    regime["adv_dec_ratio_10d"] = (regime["advances"].rolling(10).sum() /
                                   regime["declines"].rolling(10).sum().replace(0, np.nan)).round(2)
    regime.index.name = "date"
    return m, regime, A, events


# =============================================================== 4. own-history P/E from Tapetide quarterly EPS
def quarterly_file(symbol: str):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol)
    hits = sorted((ROOT / "raw" / "tapetide").glob(f"*/{safe}__fin_quarterly.json"), key=lambda p: p.parent.name)
    return hits[-1] if hits else None


def ttm_eps_series(path: Path, dates: pd.DatetimeIndex):
    """Trailing-4-quarter EPS known on each date (None if the file has no usable EPS)."""
    try:
        sec = json.loads(path.read_text(encoding="utf-8"))["data"][0]
    except (ValueError, KeyError, IndexError, TypeError):
        return None
    rows = sec.get("data") or {}
    eps_row = next((rows[k] for k in rows if re.match(r"^eps", k, re.I)), None)
    avail = {a.get("period"): a.get("available_from") for a in sec.get("availability") or []}
    if not eps_row:
        return None
    q = []
    for period, v in eps_row.items():
        try:
            q.append((pd.Timestamp(avail.get(period)), float(v), pd.Timestamp(f"01 {period}")))
        except (TypeError, ValueError):
            continue
    q.sort(key=lambda x: x[2])                                   # by fiscal period
    if len(q) < 4:
        return None
    known = []                                                    # (date TTM becomes known, ttm)
    for i in range(3, len(q)):
        four = q[i - 3:i + 1]
        if (four[-1][2] - four[0][2]).days > 300:                 # not 4 consecutive quarters
            continue
        known.append((max(x[0] for x in four), sum(x[1] for x in four)))
    if not known:
        return None
    s = pd.Series([k[1] for k in known], index=[k[0] for k in known]).sort_index()
    s = s[~s.index.duplicated(keep="last")]
    return s.reindex(dates.union(s.index)).ffill().reindex(dates)


def pe_history(m: pd.DataFrame, A: pd.DataFrame, min_days: int = 120) -> pd.DataFrame:
    cols = ["hm_pe_now", "hm_pe_median_hist", "hm_pe_percentile_hist", "hm_pe_vs_median_pct", "hm_pe_hist_days"]
    out = pd.DataFrame(np.nan, index=m.index, columns=cols)
    n = 0
    for sym in m.index:
        p = quarterly_file(sym)
        if p is None or sym not in A.columns:
            continue
        ttm = ttm_eps_series(p, A.index)
        if ttm is None:
            continue
        pe = (A[sym] / ttm.where(ttm > 0)).dropna()
        if len(pe) < min_days or pd.isna(pe.iloc[-1]) or pe.index[-1] != A.index[-1]:
            continue
        now, med = pe.iloc[-1], pe.median()
        out.loc[sym] = [now, med, (pe < now).mean() * 100, (1 - now / med) * 100, len(pe)]
        n += 1
    log.info("own-history P/E: %d stocks (Tapetide quarterly EPS + adjusted bhavcopy close)", n)
    return out


# =============================================================== main
def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Multi-year history metrics from the NSE bhavcopy")
    ap.add_argument("--date", required=True, help="YYYY-MM-DD (needs that day's NSE bhavcopy)")
    ap.add_argument("--sessions", type=int, default=760, help="how many daily files to use (default 760 ~ 3 years)")
    ap.add_argument("--regime-rows", type=int, default=500, help="rows kept in market_regime.csv (default 500)")
    ap.add_argument("--explain", metavar="SYMBOL", help="print the adjustments and adjusted closes for one symbol")
    a = ap.parse_args()

    panel = load_panel(a.date, a.sessions)
    m, regime, A, events = history_metrics(panel, a.date)
    m = m.join(pe_history(m, A))

    out_dir = ROOT / a.date
    out_dir.mkdir(parents=True, exist_ok=True)
    num = m.select_dtypes("number").columns
    m[num] = m[num].round(2)
    m.reset_index().to_csv(out_dir / "history_metrics.csv", index=False)
    regime.tail(a.regime_rows).reset_index().assign(date=lambda d: d["date"].dt.strftime("%Y-%m-%d")).to_csv(
        out_dir / "market_regime.csv", index=False)

    n_adj = sum(len(v) for v in events.values())
    last = regime.iloc[-1]
    log.info("%d stocks | %d split/bonus adjustments in %d stocks | %d unexplained big gaps",
             len(m), n_adj, len(events), int(m["hm_unexplained_gaps"].sum()))
    log.info("coverage: rs_rating %d | ret_12m %d | beta %d | pe history %d",
             m["hm_rs_rating"].notna().sum(), m["hm_ret_12m_pct"].notna().sum(),
             m["hm_beta_1y"].notna().sum(), m["hm_pe_now"].notna().sum())
    log.info("market regime %s: %.0f%% above 200-dma, %.0f%% above 50-dma, adv/dec (10d) %s",
             a.date, last["pct_above_200dma"], last["pct_above_50dma"], last["adv_dec_ratio_10d"])
    log.info("Saved %s and %s", out_dir / "history_metrics.csv", out_dir / "market_regime.csv")

    if a.explain:
        s = a.explain.upper()
        print(f"\n{s} adjustments: {events.get(s, 'none')}")
        if s in A.columns:
            raw = panel[panel.symbol == s].set_index("date")["close"]
            show = pd.DataFrame({"raw_close": raw, "adjusted_close": A[s]}).dropna()
            print(show.iloc[np.r_[0:3, len(show) // 2: len(show) // 2 + 3, -3:0]].round(2).to_string())
        if s in m.index:
            print(m.loc[s].to_string())


if __name__ == "__main__":
    main()
