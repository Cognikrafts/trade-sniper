"""
Step 1 of the shortlist pipeline: build the stock universe from the NSE CSVs.

Usage (run from the folder that contains market_data/):
    python build_universe.py --inspect              # check what columns were detected (run this first)
    python build_universe.py --date 2026-11-27      # build the universe
    python build_universe.py --date 2026-11-27 --min-turnover-cr 10

Inputs (market_data/<date>/):
    gainers.csv  losers.csv  volume_gainers.csv  upper_band_hitters.csv
    52_week_high.csv  52_week_low.csv  most_active/mainboard.csv
    most_active/sme.csv  most_active/etf.csv          (used only to exclude SME / ETF symbols)
    A list whose file is missing (NSE blocks the cloud VM) is rebuilt from the bhavcopy (bhav_lists.py);
    --lists bhavcopy always does that, --lists pages never does.
    momentum_rank.csv (momentum_rank.py, optional): with --momentum-top N, the N best-ranked liquid stocks without
    an avoid flag join as an 8th list "momentum_top"; with --drop-avoid, list members flagged avoid there
    (new 52-week low, most volatile 10%, biggest 5-day spike) are rejected. A 10-year study found those did worse.
Optional but recommended:
    market_data/bhavcopy/nse/BhavCopy_NSE_CM_<YYYYMMDD>.csv
    -> gives reliable turnover, series (EQ), and all-day-locked (circuit) detection.

Outputs (market_data/<date>/):
    universe.csv   symbols that passed every filter, ranked by attention_count
    rejected.csv   every dropped symbol with the reason (audit trail)

Rules:
  1. attention_count = number of the 7 lists a symbol appears in (counted BEFORE filtering).
  2. Drop SME and ETF symbols (from the SME/ETF tabs, series, and name patterns).
  3. Drop illiquid names: turnover below --min-turnover-cr (Rs crore).
  4. Drop circuit-stuck names: with bhavcopy, open == high == low == close (locked all day).
     Without bhavcopy, upper-band-list names are only FLAGGED (possible_circuit), not dropped.
"""
import argparse
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bhav_lists  # noqa: E402

ROOT = Path("market_data")

LISTS = {
    "gainers": "gainers.csv",
    "losers": "losers.csv",
    "volume_gainers": "volume_gainers.csv",
    "upper_band": "upper_band_hitters.csv",
    "52w_high": "52_week_high.csv",
    "52w_low": "52_week_low.csv",
    "most_active": "most_active/mainboard.csv",
}
EXCLUDE_FILES = {"sme": "most_active/sme.csv", "etf": "most_active/etf.csv"}

# candidate column names, compared after normalising (lower-case, letters/digits only)
SYMBOL_COLS = ["symbol", "tckrsymb", "scripsymbol", "securitysymbol", "scrip", "security"]
NAME_COLS = ["companyname", "securityname", "issuername", "name", "company"]
SERIES_COLS = ["sctysrs", "series"]
OPEN_COLS, HIGH_COLS = ["opnpric", "open", "openprice"], ["hghpric", "high", "highprice"]
LOW_COLS, CLOSE_COLS = ["lwpric", "low", "lowprice"], ["clspric", "close", "closeprice", "ltp"]
BHAV_TURNOVER_COLS = ["ttltrfval", "tottrdval", "turnover", "totaltradedvalue"]

ETF_PATTERN = re.compile(r"(\bETF\b|ETF$|BEES$|IETF$|EXCHANGE TRADED|\bLIQUID\b)", re.I)

log = logging.getLogger("universe")


# ------------------------------------------------------------------ helpers
def norm(c) -> str:
    return re.sub(r"[^a-z0-9]", "", str(c).lower())


def read_csv(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path, encoding="utf-8-sig", skipinitialspace=True)
    df.columns = [re.sub(r"\s+", " ", str(c)).strip() for c in df.columns]
    return df


def find_col(df, candidates):
    """First column whose normalised name equals a candidate (candidates in priority order)."""
    lookup = {norm(c): c for c in df.columns}
    for cand in candidates:
        if cand in lookup:
            return lookup[cand]
    return None


def to_num(s):
    return pd.to_numeric(s.astype(str).str.replace(r"[,\s₹]", "", regex=True), errors="coerce")


def clean_symbols(s):
    return s.astype(str).str.strip().str.upper().replace({"": pd.NA, "NAN": pd.NA})


def turnover_col_and_unit(df):
    """Find a traded-value column in a page CSV and infer its unit from the header text.
    Returns (column, multiplier_to_crore) or (None, None)."""
    for c in df.columns:
        n = norm(c)
        if "turnover" in n or "tradedvalue" in n or n.startswith("value") or "trdval" in n:
            h = str(c).lower()
            if "crore" in h or re.search(r"\bcr\b", h):
                return c, 1.0
            if "lakh" in h or "lac" in h:
                return c, 0.01
            return c, None          # column found but unit unknown
    return None, None


def latest_date_dir():
    dirs = sorted(d.name for d in ROOT.iterdir()
                  if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name))
    return dirs[-1] if dirs else None


# ------------------------------------------------------------------ inspect
def inspect(day_dir: Path):
    print(f"\nFolder: {day_dir}\n")
    for name, rel in {**LISTS, **EXCLUDE_FILES}.items():
        p = day_dir / rel
        if not p.exists():
            print(f"[MISSING] {name:15s} {rel}")
            continue
        df = read_csv(p)
        sym = find_col(df, SYMBOL_COLS)
        tcol, mult = turnover_col_and_unit(df)
        print(f"[OK] {name:15s} {rel}  rows={len(df)}")
        print(f"     columns      : {list(df.columns)}")
        print(f"     symbol column: {sym}")
        print(f"     value column : {tcol}  unit->crore multiplier: {mult}")
    print()


# ------------------------------------------------------------------ bhavcopy
def load_bhavcopy(day: str):
    ymd = day.replace("-", "")
    p = ROOT / "bhavcopy" / "nse" / f"BhavCopy_NSE_CM_{ymd}.csv"
    if not p.exists():
        log.warning("No bhavcopy at %s -> liquidity/series/circuit checks will be limited", p)
        return None
    df = read_csv(p)
    cols = {
        "symbol": find_col(df, SYMBOL_COLS), "series": find_col(df, SERIES_COLS),
        "open": find_col(df, OPEN_COLS), "high": find_col(df, HIGH_COLS),
        "low": find_col(df, LOW_COLS), "close": find_col(df, CLOSE_COLS),
        "turnover": find_col(df, BHAV_TURNOVER_COLS),
    }
    missing = [k for k, v in cols.items() if v is None]
    if missing:
        log.warning("Bhavcopy columns not detected: %s (columns are %s)", missing, list(df.columns))
    if cols["symbol"] is None:
        return None
    out = pd.DataFrame({"symbol": clean_symbols(df[cols["symbol"]])})
    for k in ("open", "high", "low", "close", "turnover"):
        out[k] = to_num(df[cols[k]]) if cols[k] else pd.NA
    out["series"] = df[cols["series"]].astype(str).str.strip().str.upper() if cols["series"] else pd.NA
    out["turnover_cr"] = out["turnover"] / 1e7           # bhavcopy values are in rupees
    out = out.dropna(subset=["symbol"]).drop_duplicates("symbol", keep="first")
    log.info("Bhavcopy loaded: %d rows", len(out))
    return out.set_index("symbol")


# ------------------------------------------------------------------ main logic
def build(day: str, min_turnover_cr: float, allowed_series: list, lists_mode: str = "auto",
          momentum_top: int = 0, drop_avoid: bool = False):
    day_dir = ROOT / day
    if not day_dir.exists():
        sys.exit(f"Folder not found: {day_dir}")

    names, page_turnover = {}, {}
    list_members, source = {}, {}
    derived = None

    # 1. read every list (NSE page file, or the same list rebuilt from the bhavcopy)
    for lname, rel in LISTS.items():
        p = day_dir / rel
        if p.exists() and lists_mode != "bhavcopy":
            df = read_csv(p)
            source[lname] = "nse"
        elif lists_mode == "pages":
            log.warning("[%s] file missing: %s", lname, rel)
            continue
        else:
            if derived is None:
                derived = bhav_lists.derive(day, ROOT, min_turnover_cr=min_turnover_cr)
                if derived:
                    bhav_lists.write(derived, day_dir)
            if lname not in derived:
                log.warning("[%s] file missing (%s) and no bhavcopy list", lname, rel)
                continue
            if lists_mode == "auto":
                log.warning("[%s] NSE page file missing (%s) -> using the bhavcopy list", lname, rel)
            df = derived[lname]
            source[lname] = "bhavcopy"
        scol = find_col(df, SYMBOL_COLS)
        if scol is None:
            log.error("[%s] no symbol column found in %s; columns: %s", lname, rel, list(df.columns))
            continue
        syms = clean_symbols(df[scol])
        df = df.assign(_sym=syms).dropna(subset=["_sym"])
        list_members[lname] = set(df["_sym"])
        log.info("[%s] %d symbols", lname, len(list_members[lname]))

        ncol = find_col(df, NAME_COLS)
        if ncol:
            for s, n in zip(df["_sym"], df[ncol]):
                names.setdefault(s, str(n))
        tcol, mult = turnover_col_and_unit(df)
        if tcol is not None and mult is not None:
            vals = to_num(df[tcol]) * mult
            for s, v in zip(df["_sym"], vals):
                if pd.notna(v):
                    page_turnover[s] = max(v, page_turnover.get(s, 0))
        elif tcol is not None:
            log.warning("[%s] value column '%s' has no unit in its header -> not used for liquidity", lname, tcol)

    mom = None
    mp = day_dir / "momentum_rank.csv"
    if (momentum_top or drop_avoid) and mp.exists():
        mom = pd.read_csv(mp).set_index("symbol")
        mom["avoid"] = mom["avoid"].astype(str).str.lower().isin(["true", "1"])
        if momentum_top:
            top = mom[~mom["avoid"]].sort_values("mom_rank").head(momentum_top)
            list_members["momentum_top"] = set(top.index)
            source["momentum_top"] = "momentum_rank"
            log.info("[momentum_top] %d symbols", len(top))
    elif momentum_top or drop_avoid:
        log.warning("momentum_rank.csv missing: no momentum_top list and no avoid filter")

    if not list_members:
        sys.exit("No list files could be read. Run with --inspect to see what was found.")
    log.info("list sources: %s", source)

    # 2. attention count (BEFORE any filtering)
    all_syms = sorted(set().union(*list_members.values()))
    rows = []
    for s in all_syms:
        member_of = [l for l, m in list_members.items() if s in m]
        rows.append({"symbol": s, "name": names.get(s, ""),
                     "attention_count": len(member_of), "lists": ";".join(member_of)})
    uni = pd.DataFrame(rows).set_index("symbol")
    log.info("Combined symbols before filtering: %d", len(uni))

    # 3. SME / ETF exclusion sets
    sme_set, etf_set = set(), set()
    for key, rel in EXCLUDE_FILES.items():
        p = day_dir / rel
        if p.exists():
            df = read_csv(p)
            scol = find_col(df, SYMBOL_COLS)
            if scol:
                (sme_set if key == "sme" else etf_set).update(clean_symbols(df[scol]).dropna())
        else:
            log.warning("[%s] exclusion file missing: %s", key, rel)

    # 4. bhavcopy
    bhav = load_bhavcopy(day)

    reasons = {}

    def reject(sym, why):
        reasons.setdefault(sym, why)

    for s in uni.index:
        nm = uni.at[s, "name"] or ""
        if s in sme_set:
            reject(s, "SME")
        elif s in etf_set or ETF_PATTERN.search(s) or ETF_PATTERN.search(nm):
            reject(s, "ETF")

    uni["close"], uni["turnover_cr"], uni["series"] = pd.NA, pd.NA, pd.NA
    uni["possible_circuit"] = False

    for s in uni.index:
        tcr = page_turnover.get(s)
        if bhav is not None and s in bhav.index:
            b = bhav.loc[s]
            uni.at[s, "series"] = b["series"]
            uni.at[s, "close"] = b["close"]
            if pd.notna(b["turnover_cr"]):
                tcr = b["turnover_cr"]
            if b["series"] not in allowed_series and pd.notna(b["series"]):
                reject(s, f"series {b['series']} (allowed: {','.join(allowed_series)})")
            o, h, l, c = b["open"], b["high"], b["low"], b["close"]
            if pd.notna(o) and o == h == l == c and pd.notna(tcr):
                reject(s, "locked at one price all day (circuit)")
        elif bhav is not None:
            reject(s, "not found in bhavcopy (SME / non-equity / suspended?)")
        uni.at[s, "turnover_cr"] = tcr
        if bhav is None and s in list_members.get("upper_band", set()):
            uni.at[s, "possible_circuit"] = True      # cannot confirm without bhavcopy

        if tcr is not None and pd.notna(tcr) and tcr < min_turnover_cr:
            reject(s, f"illiquid (turnover {tcr:.2f} cr < {min_turnover_cr} cr)")

    if mom is not None:
        for c in ("mom_rank", "mom_x", "avoid_reason"):
            uni[c] = mom[c].reindex(uni.index)
        if drop_avoid:
            for s in uni.index:
                if s in mom.index and mom.at[s, "avoid"]:
                    reject(s, f"avoid: {mom.at[s, 'avoid_reason']} (momentum_rank)")

    if all(pd.isna(uni["turnover_cr"])):
        log.warning("No turnover data available at all -> liquidity filter NOT applied. "
                    "Download the bhavcopy for %s to enable it.", day)

    # 5. write outputs
    uni["reject_reason"] = pd.Series(reasons)
    kept = uni[uni["reject_reason"].isna()].drop(columns="reject_reason")
    kept = kept.sort_values(["attention_count", "turnover_cr"], ascending=[False, False])
    rej = uni[uni["reject_reason"].notna()][["name", "attention_count", "lists", "reject_reason"]]

    kept.to_csv(day_dir / "universe.csv")
    rej.to_csv(day_dir / "rejected.csv")

    log.info("=== universe: %d kept | %d rejected ===", len(kept), len(rej))
    for why, n in rej["reject_reason"].str.replace(r"\(.*\)", "", regex=True).str.strip().value_counts().items():
        log.info("   rejected - %-45s %d", why, n)
    log.info("Saved %s and %s", day_dir / "universe.csv", day_dir / "rejected.csv")
    print("\nTop of universe:\n", kept.head(15).to_string())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY-MM-DD (default: latest folder in market_data)")
    ap.add_argument("--inspect", action="store_true", help="show detected columns per file and exit")
    ap.add_argument("--min-turnover-cr", type=float, default=5.0, help="liquidity floor in Rs crore (default 5)")
    ap.add_argument("--series", nargs="+", default=["EQ"], help="allowed NSE series (default EQ)")
    ap.add_argument("--momentum-top", type=int, default=0,
                    help="add the N best momentum_rank.csv stocks without an avoid flag (default 0 = off)")
    ap.add_argument("--drop-avoid", action="store_true",
                    help="reject list members that momentum_rank.csv flags avoid")
    ap.add_argument("--lists", choices=["auto", "pages", "bhavcopy"], default="auto",
                    help="auto: NSE page files, bhavcopy lists for missing ones (default); "
                         "pages: page files only; bhavcopy: always rebuild the lists from the bhavcopy")
    a = ap.parse_args()

    day = a.date or latest_date_dir()
    if not day:
        sys.exit("No dated folders found under market_data/")
    if a.inspect:
        inspect(ROOT / day)
    else:
        build(day, a.min_turnover_cr, [s.upper() for s in a.series], a.lists, a.momentum_top, a.drop_avoid)