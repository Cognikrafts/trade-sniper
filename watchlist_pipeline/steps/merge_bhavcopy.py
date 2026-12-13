"""
Merge NSE + BSE bhavcopy into fundamentals.csv.

Usage (run from the folder that contains market_data/):
    python merge_bhavcopy.py                        # latest dated folder
    python merge_bhavcopy.py --date 2026-11-27
    python merge_bhavcopy.py --date 2026-11-27 --min-turnover-cr 10 --series EQ BE
    python merge_bhavcopy.py --no-reprice           # keep the old close and ratios untouched

Inputs
    market_data/<date>/fundamentals.csv                       (from fundamentals_fetch.py)
    market_data/bhavcopy/nse/BhavCopy_NSE_CM_<YYYYMMDD>.csv  (from bhavcopy_downloader.py)  REQUIRED
    market_data/bhavcopy/bse/BhavCopy_BSE_CM_<YYYYMMDD>.csv                                  optional
    older NSE files in the same folder are used for 20-day liquidity / volatility / returns.

Output
    market_data/<date>/fundamentals_merged.csv   (identity + eligibility columns first)

What it does
  1. Reads each bhavcopy; keeps ONE row per NSE symbol (EQ preferred over BE, then by traded value)
     and one row per ISIN on BSE (highest traded value).
  2. Joins NSE by symbol -> gets ISIN, series, official OHLC, volume, traded value, name.
     Joins BSE by ISIN -> bse_close, BSE series, BSE traded value, price cross-check.
  3. Re-prices: close becomes the NSE bhavcopy close, and P/E, P/B, EV, EV/EBITDA, PEG are
     recomputed on that close (so every stock is valued on the same day and price source).
  3b. If fundamentals_fetch extras are present, fc_fwd_pe and fc_target_upside_pct are recomputed on the same close
     (every other extras column - fc_*, ec_*, ev_*, sr_* - passes through untouched).
  4. Adds 20-day average traded value, volatility, 1M/3M returns, distance from 52-week high/low.
  5. Applies eligibility rules -> `rank_eligible` + `exclude_reason`; soft warnings go to `flags`.

Exclusion rules (hard):  not in NSE bhavcopy | series not allowed | non-company ISIN (fund/ETF/bond)
    | ETF/fund-like name | no fundamentals | locked at one price all day | illiquid.
"""
import argparse
import logging
import math
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

try:
    import yaml
except ImportError:          # config is optional (only used for the financial-company regex)
    yaml = None

ROOT = Path("market_data")
log = logging.getLogger("merge")

# canonical field -> candidate raw column names (compared after normalising)
CANON = {
    "symbol": ["tckrsymb", "symbol"], "isin": ["isin"], "series": ["sctysrs", "series"],
    "name": ["fininstrmnm", "name"], "open": ["opnpric"], "high": ["hghpric"], "low": ["lwpric"],
    "close": ["clspric"], "prev_close": ["prvsclsgpric"], "volume": ["ttltradgvol"],
    "trades": ["ttlnboftxsexctd"], "value": ["ttltrfval"], "date": ["traddt"], "instr_id": ["fininstrmid"],
}
NUMERIC = ["open", "high", "low", "close", "prev_close", "volume", "trades", "value"]
SERIES_PRIORITY = {"EQ": 0, "BE": 1}
ETF_NAME = re.compile(r"\bETF\b|ETF$|\bBEES\b|EXCHANGE TRADED|INDEX FUND|MUTUAL FUND|GOLD BOND|\bLIQUID\b", re.I)
FINANCIAL_BLANKED = ["ev_cr", "ev_ebitda", "de_ratio", "interest_coverage", "roce_ttm", "peg",
                     "implied_exceptional_ttm"]
# Redundant or cross-check columns: moved out of the main file into <output>_audit.csv (one row per symbol)
AUDIT_COLS = ["close_universe", "close_source_old", "name_bhav", "bhav_status", "price_api", "pe_api", "pb_api",
              "pe_vs_api_pct", "pb_vs_api_pct", "corp_action_suspect",
              "bse_symbol", "bse_series", "bse_code", "bse_volume", "bse_traded_value_cr"]


# ------------------------------------------------------------------ helpers
def norm(c):
    return re.sub(r"[^a-z0-9]", "", str(c).lower())


def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir()
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and (d / "fundamentals.csv").exists())
    return ds[-1] if ds else None


def parse_dates(s):
    out = pd.to_datetime(s, format="%d-%m-%Y", errors="coerce")
    return out.fillna(pd.to_datetime(s[out.isna()], format="%Y-%m-%d", errors="coerce"))


def to_iso(s):
    """Normalise a column of mixed DD-MM-YYYY / ISO strings to YYYY-MM-DD."""
    return parse_dates(s.astype(str).where(s.notna())).dt.strftime("%Y-%m-%d")


def read_bhav(path: Path) -> pd.DataFrame:
    raw = pd.read_csv(path, dtype=str, encoding="utf-8-sig", skipinitialspace=True)
    lookup = {norm(c): c for c in raw.columns}
    out = pd.DataFrame(index=raw.index)
    for canon, cands in CANON.items():
        col = next((lookup[c] for c in cands if c in lookup), None)
        out[canon] = raw[col].astype(str).str.strip() if col else pd.NA
    missing = [k for k in ("symbol", "close") if out[k].isna().all()]
    if missing:
        raise ValueError(f"{path.name}: could not find columns for {missing}. Columns are: {list(raw.columns)}")
    for c in NUMERIC:
        out[c] = pd.to_numeric(out[c].astype(str).str.replace(",", ""), errors="coerce")
    out["symbol"] = out["symbol"].str.upper()
    out["isin"] = out["isin"].astype(str).str.upper().replace({"NAN": pd.NA, "<NA>": pd.NA})
    out["series"] = out["series"].astype(str).str.upper()
    out["date"] = parse_dates(out["date"].astype(str))
    out["value_cr"] = out["value"] / 1e7                 # bhavcopy traded value is in rupees
    return out


def one_per_symbol(df):
    """EQ before BE before the rest; ties -> higher traded value."""
    d = df.assign(_p=df["series"].map(SERIES_PRIORITY).fillna(2), _v=df["value"].fillna(0))
    d = d.sort_values(["symbol", "_p", "_v"], ascending=[True, True, False])
    return d.drop_duplicates("symbol", keep="first").drop(columns=["_p", "_v"])


def one_per_isin(df):
    d = df[df["isin"].notna()].assign(_v=df["value"].fillna(0))
    return d.sort_values("_v", ascending=False).drop_duplicates("isin", keep="first").drop(columns="_v")


def report_duplicate_columns(df):
    """Warn about columns holding identical values (skips booleans and near-constant columns)."""
    sig = {}
    for c in df.columns:
        if df[c].dtype == bool or df[c].nunique(dropna=True) < 3:
            continue
        sig.setdefault(tuple(df[c].astype(str)), []).append(c)
    dups = [v for v in sig.values() if len(v) > 1]
    for v in dups:
        log.warning("identical columns: %s", " == ".join(v))
    return dups


# ------------------------------------------------------------------ history metrics (from older NSE files)
def history_metrics(nse_dir: Path, day: str, n_files: int):
    ymd = day.replace("-", "")
    files = sorted(p for p in nse_dir.glob("BhavCopy_NSE_CM_*.csv")
                   if re.search(r"(\d{8})", p.name).group(1) <= ymd)[-n_files:]
    if not files:
        return pd.DataFrame(), 0
    closes, values = {}, {}
    for p in files:
        try:
            d = one_per_symbol(read_bhav(p)).set_index("symbol")
        except (ValueError, pd.errors.ParserError) as e:
            log.warning("history: skipping %s (%s)", p.name, str(e)[:120])
            continue
        stamp = re.search(r"(\d{8})", p.name).group(1)
        closes[stamp], values[stamp] = d["close"], d["value_cr"]
    if not closes:
        return pd.DataFrame(), 0
    C = pd.DataFrame(closes).sort_index().T.sort_index()       # rows = dates, cols = symbols
    V = pd.DataFrame(values).sort_index().T.sort_index()
    log.info("History: %d daily files used (%s -> %s)", len(C), C.index[0], C.index[-1])

    R = C.pct_change(fill_method=None)
    last20 = V.tail(20)
    r20 = R.tail(20)
    m = pd.DataFrame(index=C.columns)
    m["avg_traded_value_20d_cr"] = last20.mean()
    m["liq_days"] = last20.notna().sum()
    m["vol_20d_pct"] = r20.std() * math.sqrt(252) * 100
    m.loc[r20.notna().sum() < 15, "vol_20d_pct"] = np.nan
    m["ret_1m_pct"] = (C.iloc[-1] / C.iloc[-21] - 1) * 100 if len(C) >= 21 else np.nan
    m["ret_3m_pct"] = (C.iloc[-1] / C.iloc[-61] - 1) * 100 if len(C) >= 61 else np.nan
    m["dd_from_hist_high_pct"] = (C.iloc[-1] / C.max() - 1) * 100
    m["hist_days"] = C.notna().sum()
    # raw (unadjusted) prices: a split/bonus looks like a huge one-day move -> don't trust the numbers
    jump = R.abs().max() > 0.35
    m["corp_action_suspect"] = jump
    m.loc[jump, ["vol_20d_pct", "ret_1m_pct", "ret_3m_pct", "dd_from_hist_high_pct"]] = np.nan
    return m, len(closes)


# ------------------------------------------------------------------ main merge
def merge(day, args):
    fpath = ROOT / day / "fundamentals.csv"
    ymd = day.replace("-", "")
    nse_path = ROOT / "bhavcopy" / "nse" / f"BhavCopy_NSE_CM_{ymd}.csv"
    bse_path = ROOT / "bhavcopy" / "bse" / f"BhavCopy_BSE_CM_{ymd}.csv"
    if not fpath.exists():
        sys.exit(f"Not found: {fpath} (run fundamentals_fetch.py first)")
    if not nse_path.exists():
        have = sorted(p.name for p in nse_path.parent.glob("BhavCopy_NSE_CM_*.csv"))[-5:]
        sys.exit(f"Not found: {nse_path}\nRun: python bhavcopy_downloader.py --date {day}\nLatest NSE files present: {have}")

    f = pd.read_csv(fpath)
    f["symbol"] = f["symbol"].astype(str).str.strip().str.upper()
    f = f.drop_duplicates("symbol").copy()
    if {"rank_eligible", "bhav_status", "close_date"} & set(f.columns):
        sys.exit(f"{fpath} already contains merged columns. This script must start from the raw fundamentals.csv.")
    # keep the old values under explicit names, new values take the main names
    f = f.rename(columns={"close": "close_universe", "close_source": "close_source_old"})
    f = f.drop(columns=[c for c in ("isin", "series") if c in f.columns])
    log.info("fundamentals: %d symbols", len(f))

    # ---- NSE
    try:
        nse_raw = read_bhav(nse_path)
    except ValueError as e:
        sys.exit(str(e))
    nse = one_per_symbol(nse_raw).set_index("symbol")
    log.info("NSE bhavcopy: %d rows -> %d unique symbols", len(nse_raw), len(nse))
    cols = {"isin": "isin", "series": "series", "name": "name_bhav", "open": "open", "high": "high", "low": "low",
            "close": "close", "prev_close": "prev_close", "volume": "volume", "trades": "trades",
            "value_cr": "traded_value_cr", "date": "close_date"}
    j = nse[list(cols)].rename(columns=cols)
    m = f.join(j, on="symbol").copy()            # .copy() = defragment (wide input -> pandas PerformanceWarning)
    m["bhav_status"] = np.where(m["close"].notna(), "matched", "symbol_not_in_nse_bhavcopy")
    m["close_date"] = m["close_date"].dt.strftime("%Y-%m-%d")
    m["chg_pct"] = (m["close"] / m["prev_close"] - 1) * 100

    # ---- BSE (by ISIN)
    if bse_path.exists():
        try:
            bse = one_per_isin(read_bhav(bse_path)).set_index("isin")
        except ValueError as e:
            sys.exit(str(e))
        log.info("BSE bhavcopy: %d unique ISINs", len(bse))
        b = bse[["symbol", "series", "close", "value_cr", "volume", "instr_id"]].rename(columns={
            "symbol": "bse_symbol", "series": "bse_series", "close": "bse_close",
            "value_cr": "bse_traded_value_cr", "volume": "bse_volume", "instr_id": "bse_code"})
        m = m.join(b, on="isin").copy()
        m["bse_vs_nse_pct"] = (m["bse_close"] / m["close"] - 1) * 100
    else:
        log.warning("No BSE bhavcopy at %s -> BSE columns skipped", bse_path)
        for c in ("bse_symbol", "bse_series", "bse_close", "bse_traded_value_cr", "bse_volume", "bse_code", "bse_vs_nse_pct"):
            m[c] = np.nan

    # ---- history metrics
    hist, nfiles = history_metrics(nse_path.parent, day, args.hist_days)
    if len(hist):
        m = m.join(hist, on="symbol").copy()
    else:
        for c in ("avg_traded_value_20d_cr", "liq_days", "vol_20d_pct", "ret_1m_pct", "ret_3m_pct",
                  "dd_from_hist_high_pct", "hist_days", "corp_action_suspect"):
            m[c] = np.nan
    if nfiles < 20:
        log.warning("Only %d daily NSE files found -> liquidity/volatility/returns are limited. "
                    "Backfill with: python bhavcopy_downloader.py --from <date> --to %s", nfiles, day)

    m = m.copy()
    # ---- 52-week position (uses the API's 52-week range)
    m["pct_from_52w_high"] = (m["close"] / m["high_52w"] - 1) * 100
    m["pct_above_52w_low"] = (m["close"] / m["low_52w"] - 1) * 100

    # ---- re-price: everything price-dependent on the bhavcopy close
    m["close_source"] = np.where(m["close"].notna(), "nse_bhavcopy", m["close_source_old"])
    m["close"] = m["close"].fillna(m["close_universe"])
    if not args.no_reprice:
        reprice(m)
    if "last_results_date" in m.columns:
        m["last_results_date"] = to_iso(m["last_results_date"])

    # ---- financial companies: also use the (now reliable) bhavcopy name
    regex = "bank|financ|insurance|nbfc|lending|broking|credit|microfin|securities"
    if args.config and Path(args.config).exists() and yaml:
        regex = (yaml.safe_load(open(args.config, encoding="utf-8")) or {}).get("financial_sector_regex", regex)
    name_text = m["name"].fillna("").astype(str) + " " + m["name_bhav"].fillna("").astype(str)
    newly = name_text.str.contains(regex, case=False, regex=True) & ~m["is_financial"].fillna(False).astype(bool)
    if newly.any():
        log.info("%d symbols newly flagged as financial from the bhavcopy name", int(newly.sum()))
        m.loc[newly, "is_financial"] = True
        for c in FINANCIAL_BLANKED:
            if c in m.columns:
                m.loc[newly, c] = np.nan
    m["name"] = m["name"].where(m["name"].notna() & (m["name"].astype(str).str.strip() != ""), m["name_bhav"])

    m = m.copy()          # defragment: the steps above add many columns one by one (avoids pandas PerformanceWarning)
    eligibility(m, args)
    return m


def reprice(m):
    """Recompute price-dependent ratios on the bhavcopy close."""
    scale = m["close"] / m["price_api"]
    scale = scale.where(scale.between(0.2, 5))            # ignore absurd ratios (bad API price)
    mcap_old = m["market_cap_cr"]
    mcap_new = (mcap_old * scale).where(scale.notna(), mcap_old)
    netdebt = m["ev_cr"] - mcap_old                        # debt - cash (cash only if it was available)
    m["market_cap_cr"] = mcap_new
    m["pe"] = np.where(m["eps_ttm"] > 0, m["close"] / m["eps_ttm"], np.nan)
    m["pb"] = (m["pb"] * (mcap_new / mcap_old)).where(m["pb"].notna())
    m["ev_cr"] = mcap_new + netdebt
    m["ev_ebitda"] = np.where(m["ebitda_ttm_cr"] > 0, m["ev_cr"] / m["ebitda_ttm_cr"], np.nan)
    m["peg"] = np.where((m["eps_cagr_3y"] > 0) & m["pe"].notna(), m["pe"] / m["eps_cagr_3y"], np.nan)
    m["pe_vs_api_pct"] = (m["pe"] / m["pe_api"] - 1) * 100
    fin = m["is_financial"].fillna(False).astype(bool)
    m.loc[fin, ["ev_cr", "ev_ebitda", "peg"]] = np.nan
    # analyst-forecast ratios from fundamentals_fetch extras: also valued on the bhavcopy close
    if "fc_next_eps_est" in m.columns:
        eps_est = pd.to_numeric(m["fc_next_eps_est"], errors="coerce")
        m["fc_fwd_pe"] = np.where(eps_est > 0, m["close"] / eps_est, np.nan)
    if "fc_target_mean" in m.columns:
        tgt = pd.to_numeric(m["fc_target_mean"], errors="coerce")
        m["fc_target_upside_pct"] = np.where(tgt > 0, (tgt / m["close"] - 1) * 100, np.nan)


def eligibility(m, args):
    allowed = set(s.upper() for s in args.series)
    reasons, flags = [], []
    for _, r in m.iterrows():
        why, fl = [], []
        if r["bhav_status"] != "matched":
            why.append("not in NSE bhavcopy")
        else:
            if r["series"] not in allowed:
                why.append(f"series {r['series']}")
            isin = str(r["isin"])
            if isin not in ("nan", "<NA>", "None") and not isin.startswith("INE"):
                why.append(f"non-company ISIN {isin[:3]} (fund/ETF/bond)")
            if ETF_NAME.search(f"{r.get('name_bhav', '')} {r['symbol']}"):
                why.append("ETF/fund-like name")
            if r["open"] == r["high"] == r["low"] == r["close"] and (r["volume"] or 0) > 0:
                why.append("locked at one price (circuit)")
            liq = r["avg_traded_value_20d_cr"] if (r.get("liq_days") or 0) >= 10 else r["traded_value_cr"]
            if pd.notna(liq) and liq < args.min_turnover_cr:
                why.append(f"illiquid ({liq:.1f} cr < {args.min_turnover_cr:g} cr)")
        if (pd.isna(r.get("quarters_available")) or r.get("quarters_available") == 0) and \
                (pd.isna(r.get("annual_periods_available")) or r.get("annual_periods_available") == 0):
            why.append("no fundamentals")
        if pd.notna(r.get("eps_ttm")) and r["eps_ttm"] <= 0:
            fl.append("loss_making")
        if str(r.get("one_off_flag")) == "True":
            fl.append("one_off")
        if pd.notna(r.get("bse_vs_nse_pct")) and abs(r["bse_vs_nse_pct"]) > args.price_tol:
            fl.append("bse_nse_price_gap")
        if str(r.get("corp_action_suspect")) == "True":
            fl.append("price_jump_check_split_bonus")
        if pd.notna(r.get("hist_days")) and r["hist_days"] < 20:
            fl.append("short_price_history")
        reasons.append("; ".join(why))
        flags.append(";".join(fl))
    m["exclude_reason"] = reasons
    m["flags"] = flags
    m["rank_eligible"] = m["exclude_reason"] == ""


FRONT = ["symbol", "isin", "name", "series", "rank_eligible", "exclude_reason", "flags", "bhav_status",
         "close", "close_date", "close_source", "chg_pct", "pct_from_52w_high", "pct_above_52w_low",
         "traded_value_cr", "avg_traded_value_20d_cr", "liq_days", "vol_20d_pct", "ret_1m_pct", "ret_3m_pct",
         "dd_from_hist_high_pct", "bse_symbol", "bse_series", "bse_close", "bse_vs_nse_pct"]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Merge NSE/BSE bhavcopy into fundamentals.csv")
    ap.add_argument("--date", help="YYYY-MM-DD (default: latest folder with fundamentals.csv)")
    ap.add_argument("--series", nargs="+", default=["EQ"], help="allowed NSE series (default EQ)")
    ap.add_argument("--min-turnover-cr", type=float, default=5.0, help="liquidity floor in Rs crore (default 5)")
    ap.add_argument("--hist-days", type=int, default=60, help="how many daily NSE files to use for history metrics")
    ap.add_argument("--price-tol", type=float, default=2.0, help="flag if BSE close differs from NSE by more than this %%")
    ap.add_argument("--no-reprice", action="store_true", help="do not recompute ratios on the bhavcopy close")
    ap.add_argument("--config", default="config.yaml", help="optional: reuse financial_sector_regex from config.yaml")
    ap.add_argument("--out", help="output CSV (default market_data/<date>/fundamentals_merged.csv)")
    args = ap.parse_args()

    day = args.date or latest_date()
    if not day:
        sys.exit("No dated folder with fundamentals.csv found under market_data/")
    m = merge(day, args)

    front = [c for c in FRONT if c in m.columns]
    m = m[front + [c for c in m.columns if c not in front]]
    out = Path(args.out) if args.out else ROOT / day / "fundamentals_merged.csv"
    audit_cols = [c for c in AUDIT_COLS if c in m.columns]
    audit = m[["symbol"] + audit_cols]
    main_df = m.drop(columns=audit_cols)
    assert not main_df.columns.duplicated().any(), "duplicate column names"
    report_duplicate_columns(main_df)
    main_df.round(2).to_csv(out, index=False)
    audit_path = out.with_name(out.stem + "_audit.csv")
    audit.round(2).to_csv(audit_path, index=False)
    log.info("main file: %d columns | audit file (%d cross-check columns) -> %s", main_df.shape[1], len(audit_cols), audit_path)

    log.info("Saved %d rows -> %s", len(m), out)
    log.info("rank_eligible: %d | excluded: %d", int(m["rank_eligible"].sum()), int((~m["rank_eligible"]).sum()))
    reasons = (m.loc[~m["rank_eligible"], "exclude_reason"].str.split("; ").explode()
               .str.replace(r"\(.*\)|ISIN \w+", "", regex=True).str.strip().value_counts())
    for why, n in reasons.items():
        log.info("   excluded - %-40s %d", why, n)
    fl = m["flags"].str.split(";").explode().replace("", np.nan).dropna().value_counts()
    for why, n in fl.items():
        log.info("   flag     - %-40s %d", why, n)


if __name__ == "__main__":
    main()
