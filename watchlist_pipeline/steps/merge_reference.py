"""
Merge static reference data into the fundamentals table.

Usage (run from the folder that contains market_data/):
    python merge_reference.py                          # latest dated folder
    python merge_reference.py --date 2026-11-27
    python merge_reference.py --date 2026-11-27 --ipo-days 540

Put the reference files in  market_data/reference/ :
    EQUITY_L.csv              NSE list of securities. Columns: SYMBOL, NAME OF COMPANY, SERIES, DATE OF LISTING,
                              PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE   (comma or tab separated)
    ind_*.csv      (optional) NSE index constituent lists with an Industry column
                              (columns like: Company Name, Industry, Symbol, Series, ISIN Code), e.g. Nifty 500
    peer_overrides.csv  (optional)  your own peer groups: symbol,peer_group

Tapetide screener ratios (optional): market_data/<date>/fundamentals_screener_full.csv from fundamentals_fetch.py
    is joined as sr_<ratio name> columns (e.g. sr_current_ratio, sr_piotroski_score) for rank_stocks.py.

Corporate filings (optional, from nse_scraper.py):
    market_data/<scraper date>/corporate_filings/{board_meetings,event_calendar,corporate_actions,
                                                  financial_results,shareholding_pattern,pledged_data}/equity.csv
    The newest --corp-days folders are combined (default 5); "as of" = the newest folder's date.

Input   market_data/<date>/fundamentals_merged.csv  (from merge_bhavcopy.py), else fundamentals.csv
Output  market_data/<date>/fundamentals_enriched.csv   (+ _audit.csv with the bookkeeping columns)

Adds:  isin (filled if missing, mismatch flagged), name_official, listing_date, listing_age_years, recent_ipo,
       face_value, paid_up_value, market_lot, listed_series, industry, peer_group, peer_count.
Also:  industry 'Financial Services' marks the stock is_financial and blanks EV/debt-based metrics,
       and name is filled where it was blank.
Corporate filings add:
    next_meeting_date / next_meeting_purpose      next board meeting (board_meetings + event_calendar)
    next_results_date / next_results_confirmed     confirmed = a results meeting is announced; otherwise an
                                                  ESTIMATE (last results + 91 days, marked unconfirmed)
    days_to_results
    next_ex_date / next_corp_action               next corporate action (dividend, split, bonus, ...)
    next_dividend_ex_date / next_dividend_per_share / next_dividend_yield_pct
    fr_period_ended / fr_relating_to / fr_filed_date / fr_audited / fr_consolidated   latest results filing on NSE
    shp_as_on                                     quarter of the latest shareholding filing; promoter_pct is
                                                  filled from NSE where it was missing
    pledge_pct_of_promoter / pledge_pct_of_total  promoter shares encumbered (% of promoter shares / % of all shares)
    pledged_value_cr                              value of the encumbered promoter shares (Rs crore)
    depository_pledge_pct / depository_pledge_value_cr   shares pledged in the depository system (% of demat shares / Rs crore)
    (if fundamentals_fetch extras are present: next results date falls back to Tapetide events, and the pledge
     gap is filled from the screener ratio 'Pledged percentage'; flagged pledge_from_tapetide)
    pledge_broadcast_date (audit file)            when NSE received the disclosure. A blank pledge value means no
                                                  pledge filing was matched; 0 means a filing that reports nothing pledged.
    flags: results_soon, ex_date_soon, split_bonus_soon, fundamentals_behind_nse (NSE shows a newer results
           filing than the fundamentals source), promoter_mismatch, promoter_from_nse
"""
import argparse
import logging
import re
import sys
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path("market_data")
REF = ROOT / "reference"
log = logging.getLogger("ref")

FINANCIAL_BLANKED = ["ev_cr", "ev_ebitda", "de_ratio", "interest_coverage", "roce_ttm", "peg",
                     "implied_exceptional_ttm"]
FINANCIAL_INDUSTRY = re.compile(r"financial", re.I)
PLEDGE_ADDED = ["pledge_pct_of_promoter", "pledge_pct_of_total", "pledged_value_cr", "depository_pledge_pct",
                "depository_pledge_value_cr", "pledge_broadcast_date"]
CORP_ADDED = ["next_meeting_date", "next_meeting_purpose", "next_results_date", "next_results_confirmed",
              "next_results_source", "days_to_results", "next_ex_date", "next_corp_action", "next_dividend_ex_date",
              "next_dividend_per_share", "next_dividend_yield_pct", "fr_period_ended", "fr_relating_to",
              "fr_filed_date", "fr_audited", "fr_consolidated", "shp_as_on", "promoter_pct_nse", "shp_public_pct",
              "shp_submission_date", "corp_asof"] + PLEDGE_ADDED
# flag tokens this script owns: removed and recomputed on every run so a re-run never leaves stale flags
OWN_FLAGS = {"recent_ipo", "isin_mismatch", "not_in_equity_list", "results_soon", "ex_date_soon", "split_bonus_soon",
             "fundamentals_behind_nse", "promoter_mismatch", "pledge_from_tapetide"}
CORP_PAGES = ["board_meetings", "event_calendar", "corporate_actions", "financial_results", "shareholding_pattern", "pledged_data"]
RESULTS_RE = r"financial result|quarterly result|half.?year(?:ly)? result|annual result|\baudited\b|unaudited|\bresults?\b"
SPLIT_RE = r"split|sub-?division|bonus|consolidation"
DIV_AMOUNT_RE = re.compile(r"(?:rs\.?|re\.?|inr|\u20b9)\s*([0-9]+(?:\.[0-9]+)?)", re.I)
DATE_FORMATS = ["%d-%b-%y", "%d-%b-%Y", "%d-%m-%Y %H:%M", "%d-%m-%Y", "%Y-%m-%d"]
EST_QUARTER_DAYS = 91          # next results estimate = last results + this many days (flagged unconfirmed)
STALE_RESULT_DAYS = 400        # ignore NSE results filings whose period ended longer ago than this
# columns this script creates (dropped first so re-running on an already enriched file never duplicates them)
REF_ADDED = ["name_official", "listed_series", "listing_date", "paid_up_value", "market_lot", "face_value",
             "listing_age_years", "recent_ipo", "industry", "industry_source", "index_membership", "in_nifty500",
             "peer_group", "peer_group_source", "peer_count", "matched_equity_list", "isin_mismatch"] + CORP_ADDED
# redundant / bookkeeping columns: moved to <output>_audit.csv instead of the main file
AUDIT_COLS = ["name_official", "listed_series", "industry", "industry_source", "matched_equity_list",
              "isin_mismatch", "paid_up_value", "market_lot", "in_nifty500",
              "corp_asof", "next_results_source", "promoter_pct_nse", "shp_public_pct", "shp_submission_date",
              "pledge_broadcast_date"]


def norm(c):
    return re.sub(r"[^a-z0-9]", "", str(c).lower())


def read_flexible(path: Path) -> pd.DataFrame:
    """CSV or tab-separated; header names stripped of stray spaces."""
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        head = fh.readline()
    sep = "\t" if head.count("\t") > head.count(",") else ","
    df = pd.read_csv(path, sep=sep, dtype=str, encoding="utf-8-sig", skipinitialspace=True)
    df.columns = [re.sub(r"\s+", " ", str(c)).strip() for c in df.columns]
    return df


def pick_col(df, candidates):
    lookup = {norm(c): c for c in df.columns}
    return next((lookup[c] for c in candidates if c in lookup), None)


def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir() if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name)
                and ((d / "fundamentals_merged.csv").exists() or (d / "fundamentals.csv").exists()))
    return ds[-1] if ds else None


def parse_listing_date(s):
    out = pd.to_datetime(s, format="%d-%b-%y", errors="coerce")
    return out.fillna(pd.to_datetime(s[out.isna()], format="%d-%b-%Y", errors="coerce"))


# ------------------------------------------------------------------ reference loaders
def load_equity_list():
    files = sorted(REF.glob("EQUITY_L*.csv")) + sorted(REF.glob("equity_l*.csv"))
    if not files:
        sys.exit(f"No EQUITY_L.csv in {REF}. Download NSE's list of securities and save it there.")
    raw = read_flexible(files[0])
    cols = {
        "symbol": pick_col(raw, ["symbol"]),
        "name_official": pick_col(raw, ["nameofcompany", "companyname"]),
        "listed_series": pick_col(raw, ["series"]),
        "listing": pick_col(raw, ["dateoflisting"]),
        "paid_up_value": pick_col(raw, ["paidupvalue"]),
        "market_lot": pick_col(raw, ["marketlot"]),
        "isin_ref": pick_col(raw, ["isinnumber", "isincode", "isin"]),
        "face_value": pick_col(raw, ["facevalue"]),
    }
    if cols["symbol"] is None:
        sys.exit(f"{files[0].name}: no SYMBOL column. Columns found: {list(raw.columns)}")
    eq = pd.DataFrame({k: raw[v].astype(str).str.strip() if v else np.nan for k, v in cols.items()})
    eq["symbol"] = eq["symbol"].str.upper()
    eq["isin_ref"] = eq["isin_ref"].astype(str).str.upper().replace({"NAN": np.nan})
    eq["listing_date"] = parse_listing_date(eq.pop("listing"))
    for c in ("paid_up_value", "market_lot", "face_value"):
        eq[c] = pd.to_numeric(eq[c], errors="coerce")
    eq = eq.drop_duplicates("symbol", keep="first")
    log.info("EQUITY_L: %s -> %d securities", files[0].name, len(eq))
    return eq


def index_name(stem):
    """ind_nifty500list -> nifty500 ; ind_niftymicrocap250_list -> niftymicrocap250"""
    return re.sub(r"^ind_|_?list$", "", stem, flags=re.I).lower()


def load_industry():
    """Returns (industry table: one row per symbol, membership: symbol -> 'nifty500;niftymicrocap250') or (None, None)."""
    files = sorted(REF.glob("ind_*.csv"))
    frames = []
    for p in files:
        raw = read_flexible(p)
        s, i, isn = pick_col(raw, ["symbol"]), pick_col(raw, ["industry", "sector"]), pick_col(raw, ["isincode", "isin"])
        if s is None or i is None:
            log.warning("%s: no Symbol/Industry column (found %s) - skipped", p.name, list(raw.columns))
            continue
        frames.append(pd.DataFrame({"symbol": raw[s].astype(str).str.strip().str.upper(),
                                    "industry": raw[i].astype(str).str.strip(),
                                    "isin_ind": raw[isn].astype(str).str.strip().str.upper() if isn else np.nan,
                                    "industry_source": index_name(p.stem)}))
        log.info("industry file %s -> %d symbols (index '%s')", p.name, len(raw), index_name(p.stem))
    if not frames:
        log.warning("No ind_*.csv in %s -> industry / peer_group will be 'Unclassified'. "
                    "Add NSE index constituent lists (e.g. Nifty 500) to fill them.", REF)
        return None, None
    allf = pd.concat(frames)
    membership = allf.groupby("symbol")["industry_source"].agg(lambda x: ";".join(dict.fromkeys(x)))
    return allf.drop_duplicates("symbol", keep="first"), membership      # earlier (sorted) files win for industry


def load_overrides():
    p = REF / "peer_overrides.csv"
    if not p.exists():
        return None
    raw = read_flexible(p)
    s, g = pick_col(raw, ["symbol"]), pick_col(raw, ["peergroup"])
    if s is None or g is None:
        log.warning("peer_overrides.csv needs columns: symbol,peer_group")
        return None
    out = pd.DataFrame({"symbol": raw[s].str.strip().str.upper(), "peer_override": raw[g].str.strip()})
    log.info("peer overrides: %d symbols", len(out))
    return out.drop_duplicates("symbol")


# ------------------------------------------------------------------ corporate filings (from nse_scraper.py)
def norm_name(s):
    """Company name -> comparison key: 'V.S.T Tillers Tractors Limited' ~ 'vst tillers tractors'."""
    s = str(s).lower().replace("&", " and ")
    s = re.sub(r"\(.*?\)", " ", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    s = re.sub(r"\b(limited|ltd)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def name_to_symbol(eq):
    """official company name (EQUITY_L) -> symbol. Ambiguous names are dropped rather than guessed."""
    d = eq.dropna(subset=["name_official"]).copy()
    d["k"] = d["name_official"].map(norm_name)
    d = d[d["k"] != ""]
    d = d[d["k"].map(d["k"].value_counts()) == 1]
    return dict(zip(d["k"], d["symbol"]))


def parse_any(s):
    """Parse mixed NSE date strings: 04-Dec-26, 04-Dec-2026, 01-12-2026 21:50, 01-12-2026, 2026-12-01."""
    s = s.astype(str).str.strip().replace({"": np.nan, "-": np.nan, "nan": np.nan, "NaT": np.nan, "None": np.nan})
    out = pd.Series(pd.NaT, index=s.index, dtype="datetime64[ns]")
    for fmt in DATE_FORMATS:
        mask = out.isna() & s.notna()
        if not mask.any():
            break
        out.loc[mask] = pd.to_datetime(s[mask], format=fmt, errors="coerce")
    return out


def iso(s):
    return s.dt.strftime("%Y-%m-%d")


def corp_col(df, *prefixes):
    """First column whose normalised name starts with one of the prefixes (headers hold stray spaces/newlines)."""
    for c in df.columns:
        if any(norm(c).startswith(p) for p in prefixes):
            return c
    return None


def read_corp(path: Path):
    """Read an NSE corporate-filing CSV. Headers may contain line breaks (e.g. "SYMBOL \\n"); comma or tab separated."""
    if not path.exists():
        return None
    df = None
    for sep in (",", "\t"):
        try:
            df = pd.read_csv(path, sep=sep, dtype=str, encoding="utf-8-sig", skipinitialspace=True)
        except (pd.errors.ParserError, pd.errors.EmptyDataError):
            df = None
            continue
        if df.shape[1] > 1:
            break
    if df is None or df.shape[1] <= 1:
        return None
    df.columns = [re.sub(r"\s+", " ", str(c)).strip() for c in df.columns]
    df = df.loc[:, [c for c in df.columns if not c.lower().startswith("unnamed")]]
    return df.fillna("").apply(lambda col: col.astype(str).str.replace(r"\s+", " ", regex=True).str.strip())


def find_corp_folders(args):
    """Newest-first list of (date string, <date>/corporate_filings folder)."""
    if args.corp_dir:
        p = Path(args.corp_dir)
        stamp = p.parent.name if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.parent.name) else datetime.now().strftime("%Y-%m-%d")
        return [(stamp, p)]
    dirs = sorted((d for d in ROOT.iterdir() if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name)
                   and (d / "corporate_filings").exists()), key=lambda d: d.name, reverse=True)
    return [(d.name, d / "corporate_filings") for d in dirs[: args.corp_days]]


def load_corp_page(folders, page):
    frames = [read_corp(p / page / "equity.csv") for _, p in folders]
    frames = [f for f in frames if f is not None and len(f)]
    return pd.concat(frames, ignore_index=True).drop_duplicates() if frames else None


def join_unique(x, limit=120):
    return "; ".join(dict.fromkeys(p for p in x if p))[:limit]


def first_amount(texts):
    for t in texts:
        m = DIV_AMOUNT_RE.search(str(t))
        if m:
            return float(m.group(1))
    return np.nan


def meeting_features(frames, asof):
    """Next board meeting (any purpose) and next RESULTS meeting, from board_meetings + event_calendar."""
    parts = []
    for df, src in frames:
        if df is None:
            continue
        sc, pc, dc = corp_col(df, "symbol"), corp_col(df, "purpose"), corp_col(df, "details")
        dtc = corp_col(df, "meetingdate") or corp_col(df, "date")
        if not sc or not dtc:
            log.warning("%s: SYMBOL / date column not found (columns: %s)", src, list(df.columns))
            continue
        parts.append(pd.DataFrame({"symbol": df[sc].str.upper(), "purpose": df[pc] if pc else "",
                                   "details": df[dc] if dc else "", "date": parse_any(df[dtc]), "source": src}))
    if not parts:
        return None
    mt = pd.concat(parts, ignore_index=True).dropna(subset=["date"])
    mt = mt[mt["date"] >= asof].drop_duplicates(["symbol", "date", "purpose"])
    if mt.empty:
        return None
    mt["is_results"] = (mt["purpose"] + " " + mt["details"]).str.contains(RESULTS_RE, case=False, regex=True, na=False)
    out = pd.DataFrame(index=pd.Index(sorted(mt["symbol"].unique()), name="symbol"))
    nxt = mt[mt["date"] == mt.groupby("symbol")["date"].transform("min")]
    out["next_meeting_date"] = nxt.groupby("symbol")["date"].min()
    out["next_meeting_purpose"] = nxt.groupby("symbol")["purpose"].agg(join_unique)
    res = mt[mt["is_results"]]
    if not res.empty:
        rn = res[res["date"] == res.groupby("symbol")["date"].transform("min")]
        out["next_results_date"] = rn.groupby("symbol")["date"].min()
        out["next_results_source"] = rn.groupby("symbol")["source"].agg(
            lambda x: "board_meeting" if "board_meeting" in set(x) else "event_calendar")
    return out


def action_features(df, asof, split_window_days=30):
    """Next corporate action, next dividend (+ amount per share), and symbols with a split/bonus coming soon."""
    if df is None:
        return None, set()
    sc, pc, ec = corp_col(df, "symbol"), corp_col(df, "purpose"), corp_col(df, "exdate")
    if not sc or not ec:
        log.warning("corporate_actions: SYMBOL / EX-DATE column not found (columns: %s)", list(df.columns))
        return None, set()
    ca = pd.DataFrame({"symbol": df[sc].str.upper(), "purpose": df[pc] if pc else "", "ex": parse_any(df[ec])})
    ca = ca.dropna(subset=["ex"])
    ca = ca[ca["ex"] >= asof].drop_duplicates()
    if ca.empty:
        return None, set()
    out = pd.DataFrame(index=pd.Index(sorted(ca["symbol"].unique()), name="symbol"))
    nxt = ca[ca["ex"] == ca.groupby("symbol")["ex"].transform("min")]
    out["next_ex_date"] = nxt.groupby("symbol")["ex"].min()
    out["next_corp_action"] = nxt.groupby("symbol")["purpose"].agg(join_unique)
    div = ca[ca["purpose"].str.contains("dividend", case=False, na=False)]
    if not div.empty:
        dn = div[div["ex"] == div.groupby("symbol")["ex"].transform("min")]
        out["next_dividend_ex_date"] = dn.groupby("symbol")["ex"].min()
        out["next_dividend_per_share"] = dn.groupby("symbol")["purpose"].agg(first_amount)
    soon = ca[ca["purpose"].str.contains(SPLIT_RE, case=False, regex=True, na=False)
              & ((ca["ex"] - asof).dt.days <= split_window_days)]
    return out, set(soon["symbol"])


def result_features(df, nmap, asof):
    """Latest results filing per company. The file has company names only -> mapped to symbols via EQUITY_L."""
    if df is None:
        return None, []
    nc, pe, rel = corp_col(df, "companyname", "company"), corp_col(df, "periodended"), corp_col(df, "relatingto")
    aud, cons = corp_col(df, "auditedunaudited"), corp_col(df, "consolidated")
    filed = corp_col(df, "exchangedissemination") or corp_col(df, "exchangereceived")
    if not nc or not pe:
        log.warning("financial_results: company / PERIOD ENDED column not found (columns: %s)", list(df.columns))
        return None, []
    fr = pd.DataFrame({"name": df[nc], "symbol": df[nc].map(norm_name).map(nmap), "pe": parse_any(df[pe]),
                       "rel": df[rel] if rel else "", "aud": df[aud] if aud else "",
                       "is_cons": df[cons].str.lower().str.startswith("consolidated") if cons else False,
                       "filed": parse_any(df[filed]) if filed else pd.NaT})
    unmatched = sorted(fr.loc[fr["symbol"].isna(), "name"].unique())
    fr = fr.dropna(subset=["symbol", "pe"])
    fr = fr[fr["pe"] >= asof - pd.Timedelta(days=STALE_RESULT_DAYS)]
    if fr.empty:
        return None, unmatched
    cons_keys = set(zip(fr.loc[fr["is_cons"], "symbol"], fr.loc[fr["is_cons"], "pe"]))
    latest = fr.sort_values(["pe", "filed"]).groupby("symbol").tail(1).set_index("symbol")
    out = pd.DataFrame({"fr_period_ended": latest["pe"], "fr_relating_to": latest["rel"],
                        "fr_filed_date": latest["filed"].dt.normalize(), "fr_audited": latest["aud"]})
    out["fr_consolidated"] = [(s, p) in cons_keys for s, p in zip(latest.index, latest["pe"])]
    return out, unmatched


def holding_features(df, nmap):
    """Latest shareholding-pattern filing per company (promoter / public % and the quarter it refers to)."""
    if df is None:
        return None, []
    nc, pc, pub = corp_col(df, "company"), corp_col(df, "promoter"), corp_col(df, "public")
    ason, sub = corp_col(df, "ason"), corp_col(df, "submission")
    if not nc or not pc or not ason:
        log.warning("shareholding_pattern: company / PROMOTER / AS ON DATE column not found (columns: %s)", list(df.columns))
        return None, []
    num = lambda c: pd.to_numeric(df[c].str.replace("%", "", regex=False), errors="coerce") if c else np.nan
    sh = pd.DataFrame({"name": df[nc], "symbol": df[nc].map(norm_name).map(nmap), "promoter": num(pc),
                       "public": num(pub), "as_on": parse_any(df[ason]),
                       "sub": parse_any(df[sub]) if sub else pd.NaT})
    unmatched = sorted(sh.loc[sh["symbol"].isna(), "name"].unique())
    sh = sh.dropna(subset=["symbol", "as_on"])
    if sh.empty:
        return None, unmatched
    latest = sh.sort_values(["as_on", "sub"]).groupby("symbol").tail(1).set_index("symbol")
    return pd.DataFrame({"shp_as_on": latest["as_on"], "promoter_pct_nse": latest["promoter"],
                         "shp_public_pct": latest["public"], "shp_submission_date": latest["sub"]}), unmatched


def pledge_features(df, nmap):
    """Latest pledge disclosure per company (NSE 'pledged data': promoter shares encumbered + depository pledges)."""
    if df is None:
        return None, []

    def find(*parts, start=None):
        for c in df.columns:
            n = norm(c)
            if (start is None or n.startswith(start)) and all(p in n for p in parts):
                return c
        return None

    nc = corp_col(df, "nameofcompany", "company")
    c_prom = find("encumbered", "ofpromotershares")
    c_tot = find("encumbered", "oftotalshares")
    c_val = find("encumbered", "values")
    c_dep = find("pledgedemat")
    c_depv = find(start="valuesrs")
    c_bc = corp_col(df, "broadcastdate")
    if not nc or not (c_prom or c_dep):
        log.warning("pledged_data: company / pledge columns not found (columns: %s)", list(df.columns))
        return None, []
    num = lambda c: pd.to_numeric(df[c].str.replace(",", "", regex=False).str.replace("%", "", regex=False),
                                  errors="coerce") if c else np.nan
    pl = pd.DataFrame({"name": df[nc], "symbol": df[nc].map(norm_name).map(nmap),
                       "pledge_pct_of_promoter": num(c_prom), "pledge_pct_of_total": num(c_tot),
                       "pledged_value_cr": num(c_val), "depository_pledge_pct": num(c_dep),
                       "depository_pledge_value_cr": num(c_depv),
                       "bc": parse_any(df[c_bc]) if c_bc else pd.NaT})
    unmatched = sorted(pl.loc[pl["symbol"].isna(), "name"].unique())
    pl = pl.dropna(subset=["symbol"])
    if pl.empty:
        return None, unmatched
    latest = pl.sort_values("bc").groupby("symbol").tail(1).set_index("symbol")
    out = latest[["pledge_pct_of_promoter", "pledge_pct_of_total", "pledged_value_cr", "depository_pledge_pct",
                  "depository_pledge_value_cr"]].copy()
    out["pledge_broadcast_date"] = latest["bc"]
    return out, unmatched


def add_screener_full(m, day, args):
    """Join market_data/<date>/fundamentals_screener_full.csv (every Tapetide screener ratio, one sr_<name> column each,
    written by fundamentals_fetch.py for the stocks it fetched extras for). Only columns not already in the table
    are added, so the headline sr_* columns are never overwritten. rank_stocks.py reads them via screener_components."""
    p = Path(args.screener) if args.screener else ROOT / day / "fundamentals_screener_full.csv"
    if args.no_screener:
        return m
    if not p.exists():
        log.info("no %s -> full screener ratios not joined (run fundamentals_fetch.py with extras)", p.name)
        return m
    sc = pd.read_csv(p)
    sc["symbol"] = sc["symbol"].astype(str).str.strip().str.upper()
    sc = sc.drop_duplicates("symbol", keep="last").set_index("symbol")
    new = [c for c in sc.columns if c not in m.columns]
    m = m.join(sc[new], on="symbol").copy()
    got = int(m[new].notna().any(axis=1).sum()) if new else 0
    log.info("screener full: %d ratio columns joined for %d symbols (%s)", len(new), got, p.name)
    return m


def add_corporate(m, eq, args):
    """Join the six corporate-filing files to the table. Returns (table, {flag name: boolean mask})."""
    masks = {}
    folders = find_corp_folders(args)
    if not folders:
        log.warning("No <date>/corporate_filings folder under %s -> corporate columns left empty. "
                    "Run: python nse_scraper.py --group corporate", ROOT)
        for c in CORP_ADDED:
            m[c] = np.nan
        return m, masks
    asof = (pd.Timestamp(args.asof) if args.asof else pd.Timestamp(folders[0][0])).normalize()
    log.info("corporate filings: %d folder(s) %s | as of %s", len(folders), [d for d, _ in folders], asof.date())
    pages = {p: load_corp_page(folders, p) for p in CORP_PAGES}
    for p, df in pages.items():
        log.info("   %-22s %s", p, f"{len(df)} rows" if df is not None else "MISSING / empty")
    nmap = name_to_symbol(eq)

    meet = meeting_features([(pages["board_meetings"], "board_meeting"), (pages["event_calendar"], "event_calendar")], asof)
    act, split_syms = action_features(pages["corporate_actions"], asof)
    res, un_res = result_features(pages["financial_results"], nmap, asof)
    hold, un_hold = holding_features(pages["shareholding_pattern"], nmap)
    pled, un_pl = pledge_features(pages["pledged_data"], nmap)
    for label, un in (("financial_results", un_res), ("shareholding_pattern", un_hold), ("pledged_data", un_pl)):
        if un:
            log.warning("%s: %d company names not matched to a symbol (e.g. %s)", label, len(un), "; ".join(un[:5]))

    for t in (meet, act, res, hold, pled):
        if t is not None and len(t):
            m = m.join(t, on="symbol").copy()
    m = m.copy()
    for c in CORP_ADDED:
        if c not in m.columns:
            m[c] = np.nan
    m = m.copy()
    for c in ("next_meeting_purpose", "next_corp_action", "fr_relating_to", "fr_audited", "next_results_source"):
        m[c] = m[c].astype(object)                    # text columns must accept strings even when nothing joined

    m = m.copy()
    today = asof
    # next results date: confirmed (announced) else an unconfirmed estimate
    m["next_results_date"] = pd.to_datetime(m["next_results_date"])
    # second confirmed source: Tapetide events (fundamentals_fetch extras) where NSE filings have no meeting
    if "ev_next_result_date" in m.columns:
        ev = parse_any(m["ev_next_result_date"])
        use_ev = m["next_results_date"].isna() & ev.notna() & (ev >= today)
        m.loc[use_ev, "next_results_date"] = ev[use_ev]
        m.loc[use_ev, "next_results_source"] = "tapetide_events"
        log.info("next results date taken from Tapetide events for %d symbols NSE had nothing for", int(use_ev.sum()))
    conf = pd.Series(np.nan, index=m.index, dtype="object")
    conf[m["next_results_date"].notna()] = True
    m["next_results_confirmed"] = conf
    if not args.no_estimate and "last_results_date" in m.columns:
        last = parse_any(m["last_results_date"])
        est = last + pd.Timedelta(days=EST_QUARTER_DAYS)
        use = m["next_results_date"].isna() & est.notna() & (est >= today)
        m.loc[use, "next_results_date"] = est[use]
        m.loc[use, "next_results_confirmed"] = False
        m.loc[use, "next_results_source"] = "estimate"
    m["days_to_results"] = (pd.to_datetime(m["next_results_date"]) - today).dt.days
    close = pd.to_numeric(m["close"], errors="coerce") if "close" in m.columns else np.nan
    m["next_dividend_yield_pct"] = pd.to_numeric(m["next_dividend_per_share"], errors="coerce") / close * 100

    # promoter holding: fill gaps from NSE, flag disagreements
    prom = pd.to_numeric(m["promoter_pct"], errors="coerce") if "promoter_pct" in m.columns else pd.Series(np.nan, index=m.index)
    nse_p = pd.to_numeric(m["promoter_pct_nse"], errors="coerce")
    fill = prom.isna() & nse_p.notna()
    if "promoter_pct" in m.columns:
        m.loc[fill, "promoter_pct"] = nse_p[fill]
    else:
        m["promoter_pct"] = np.where(fill, nse_p, np.nan)
    masks["promoter_from_nse"] = fill
    masks["promoter_mismatch"] = prom.notna() & nse_p.notna() & ((prom - nse_p).abs() > 1.0)

    # pledge: NSE pledged data first; Tapetide's screener ratio 'Pledged percentage' (% of promoter shares) fills gaps
    pl_from_tt = pd.Series(False, index=m.index)
    if "sr_pledged_pct" in m.columns:
        tt = pd.to_numeric(m["sr_pledged_pct"], errors="coerce")
        pl_from_tt = pd.to_numeric(m["pledge_pct_of_promoter"], errors="coerce").isna() & tt.notna()
        m.loc[pl_from_tt, "pledge_pct_of_promoter"] = tt[pl_from_tt]
        log.info("pledge filled from Tapetide screener ratio for %d symbols with no NSE pledge filing", int(pl_from_tt.sum()))
    masks["pledge_from_tapetide"] = pl_from_tt

    # flags
    masks["results_soon"] = (m["next_results_confirmed"] == True) & (m["days_to_results"] <= args.soon_days)   # noqa: E712
    masks["ex_date_soon"] = (pd.to_datetime(m["next_ex_date"]) - today).dt.days <= args.soon_days
    masks["split_bonus_soon"] = m["symbol"].isin(split_syms)
    if "last_results_date" in m.columns:
        masks["fundamentals_behind_nse"] = pd.to_datetime(m["fr_filed_date"]) > parse_any(m["last_results_date"]) + pd.Timedelta(days=1)
    else:
        masks["fundamentals_behind_nse"] = pd.Series(False, index=m.index)

    for c in ("next_meeting_date", "next_results_date", "next_ex_date", "next_dividend_ex_date", "fr_period_ended",
              "fr_filed_date", "shp_as_on", "shp_submission_date", "pledge_broadcast_date"):
        m[c] = iso(pd.to_datetime(m[c]))
    m["corp_asof"] = asof.strftime("%Y-%m-%d")
    log.info("corporate coverage: results date %d (confirmed %d) | next action %d | dividend %d | latest results filing %d | shareholding %d | pledge %d",
             int(m["next_results_date"].notna().sum()), int((m["next_results_confirmed"] == True).sum()),   # noqa: E712
             int(m["next_ex_date"].notna().sum()), int(m["next_dividend_ex_date"].notna().sum()),
             int(m["fr_period_ended"].notna().sum()), int(m["shp_as_on"].notna().sum()),
             int(m["pledge_pct_of_promoter"].notna().sum()))
    return m, masks


def apply_flags(m, masks):
    """Rebuild the flags column: keep tokens from earlier steps, drop this script's own old tokens, add current ones."""
    base = (m["flags"] if "flags" in m.columns else pd.Series("", index=m.index)).fillna("").astype(str)
    base = base.map(lambda x: ";".join(t for t in dict.fromkeys(x.split(";")) if t and t != "nan" and t not in OWN_FLAGS))
    for name, mask in masks.items():
        mask = mask.fillna(False).astype(bool)
        base = base.where(~mask, (base + ";" + name).str.strip(";"))
    m["flags"] = base


# ------------------------------------------------------------------ merge
def enrich(day, args):
    base = ROOT / day
    inp = Path(args.input) if args.input else (base / "fundamentals_merged.csv" if (base / "fundamentals_merged.csv").exists()
                                                else base / "fundamentals.csv")
    if not inp.exists():
        sys.exit(f"Input not found: {inp}")
    log.info("input: %s", inp)
    f = pd.read_csv(inp)
    f["symbol"] = f["symbol"].astype(str).str.strip().str.upper()
    f = f.drop(columns=[c for c in REF_ADDED if c in f.columns])        # idempotent: safe to re-run
    f = f.drop_duplicates("symbol").copy()          # .copy() = defragment (wide input -> pandas PerformanceWarning)
    n0 = len(f)

    # ---- EQUITY_L: by symbol, then by ISIN for anything left
    eq = load_equity_list()
    ref_cols = ["name_official", "listed_series", "listing_date", "paid_up_value", "market_lot", "face_value", "isin_ref"]
    m = f.join(eq.set_index("symbol")[ref_cols], on="symbol").copy()
    if "isin" in m.columns:
        missing = m["name_official"].isna() & m["isin"].notna()
        if missing.any():
            by_isin = eq.dropna(subset=["isin_ref"]).drop_duplicates("isin_ref").set_index("isin_ref")[
                [c for c in ref_cols if c != "isin_ref"]]
            for c in by_isin.columns:
                m.loc[missing, c] = m.loc[missing, "isin"].map(by_isin[c])
            log.info("matched %d more symbols by ISIN (symbol changed?)", int(m.loc[missing, "name_official"].notna().sum()))
        m["isin_mismatch"] = m["isin"].notna() & m["isin_ref"].notna() & (m["isin"] != m["isin_ref"])
        m["isin"] = m["isin"].fillna(m["isin_ref"])
    else:
        m["isin"] = m["isin_ref"]
        m["isin_mismatch"] = False
    m = m.drop(columns=["isin_ref"]).copy()
    m["matched_equity_list"] = m["name_official"].notna()

    m = m.copy()
    # ---- listing age / recent IPO
    as_of = pd.to_datetime(m["close_date"], errors="coerce").max() if "close_date" in m.columns else pd.NaT
    if pd.isna(as_of):
        as_of = pd.Timestamp(datetime.now().date())
    m["listing_age_years"] = (as_of - m["listing_date"]).dt.days / 365.25
    m["recent_ipo"] = (as_of - m["listing_date"]).dt.days < args.ipo_days
    m["listing_date"] = m["listing_date"].dt.strftime("%Y-%m-%d")

    # ---- names
    if "name" in m.columns:
        m["name"] = m["name"].astype(object)          # an all-blank column is read as float; text must fit
        blank = m["name"].isna() | (m["name"].astype(str).str.strip() == "")
        m.loc[blank, "name"] = m.loc[blank, "name_official"]
    else:
        m["name"] = m["name_official"]

    # ---- industry + peer group
    ind, membership = load_industry()
    if ind is not None:
        m = m.join(ind.set_index("symbol")[["industry", "industry_source"]], on="symbol").copy()
        m["index_membership"] = m["symbol"].map(membership)
        left = m["industry"].isna() & m["isin"].notna()               # symbol changed? match by ISIN
        if left.any() and ind["isin_ind"].notna().any():
            by_isin = ind.dropna(subset=["isin_ind"]).drop_duplicates("isin_ind").set_index("isin_ind")
            m.loc[left, "industry"] = m.loc[left, "isin"].map(by_isin["industry"])
            m.loc[left, "index_membership"] = m.loc[left, "isin"].map(by_isin["industry_source"])
        m["in_nifty500"] = m["index_membership"].fillna("").str.contains("nifty500")
    else:
        m["industry"], m["industry_source"], m["index_membership"], m["in_nifty500"] = np.nan, np.nan, np.nan, False
    for c in ("industry", "industry_source", "index_membership"):
        if c in m.columns:
            m[c] = m[c].astype(object)
    ov = load_overrides()
    if ov is not None:
        m = m.join(ov.set_index("symbol"), on="symbol").copy()
    else:
        m["peer_override"] = np.nan
    m = m.copy()
    m["peer_override"] = m["peer_override"].astype(object)      # all-blank column is float64; text fill values need object
    m["industry"] = m["industry"].astype(object)
    m["peer_group"] = m["peer_override"].fillna(m["industry"]).fillna("Unclassified")
    m["peer_group_source"] = np.select([m["peer_override"].notna(), m["industry"].notna()],
                                       ["override", "nse_industry"], "unclassified")
    m = m.drop(columns=["peer_override"])
    pool = m[m["rank_eligible"] == True] if "rank_eligible" in m.columns else m     # noqa: E712
    counts = pool["peer_group"].value_counts()
    m["peer_count"] = m["peer_group"].map(counts).fillna(0).astype(int)

    # ---- financial companies by industry
    if not args.no_industry_financial and "is_financial" in m.columns:
        isfin = m["industry"].fillna("").str.contains(FINANCIAL_INDUSTRY)
        new = isfin & ~m["is_financial"].fillna(False).astype(bool)
        if new.any():
            log.info("%d symbols newly marked financial from NSE industry", int(new.sum()))
            m.loc[new, "is_financial"] = True
            for c in FINANCIAL_BLANKED:
                if c in m.columns:
                    m.loc[new, c] = np.nan

    # ---- full Tapetide screener ratio set (optional)
    m = add_screener_full(m, day, args)

    # ---- corporate filings + flags
    masks = {"recent_ipo": m["recent_ipo"], "isin_mismatch": m["isin_mismatch"], "not_in_equity_list": ~m["matched_equity_list"]}
    if args.no_corporate:
        for c in CORP_ADDED:
            m[c] = np.nan
    else:
        m, corp_masks = add_corporate(m, eq, args)
        masks.update(corp_masks)
    m = m.copy()
    apply_flags(m, masks)

    assert len(m) == n0, "row count changed"
    return m


FRONT = ["symbol", "isin", "name", "series", "rank_eligible", "exclude_reason", "flags", "bhav_status",
         "peer_group", "peer_group_source", "peer_count", "index_membership", "listing_date", "listing_age_years", "recent_ipo", "face_value",
         "next_results_date", "next_results_confirmed", "days_to_results", "next_meeting_date", "next_meeting_purpose",
         "next_ex_date", "next_corp_action", "next_dividend_per_share", "next_dividend_yield_pct",
         "is_financial", "close", "close_date"]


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


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Merge static reference data into the fundamentals table")
    ap.add_argument("--date", help="YYYY-MM-DD (default: latest folder)")
    ap.add_argument("--input", help="input CSV (default: fundamentals_merged.csv, else fundamentals.csv)")
    ap.add_argument("--out", help="output CSV (default market_data/<date>/fundamentals_enriched.csv)")
    ap.add_argument("--ipo-days", type=int, default=365, help="listed fewer than this many days -> recent_ipo (default 365)")
    ap.add_argument("--no-industry-financial", action="store_true", help="do not mark 'Financial Services' as financial")
    ap.add_argument("--no-corporate", action="store_true", help="skip the corporate-filings step")
    ap.add_argument("--corp-days", type=int, default=5, help="combine the newest N dated corporate_filings folders (default 5)")
    ap.add_argument("--corp-dir", help="use this corporate_filings folder instead of searching market_data/")
    ap.add_argument("--asof", help="YYYY-MM-DD: what counts as 'upcoming' (default: date of the newest corporate_filings folder)")
    ap.add_argument("--soon-days", type=int, default=10, help="results / ex-date within this many days -> flagged (default 10)")
    ap.add_argument("--screener", help="full screener ratio csv (default market_data/<date>/fundamentals_screener_full.csv)")
    ap.add_argument("--no-screener", action="store_true", help="do not join the full screener ratio file")
    ap.add_argument("--no-estimate", action="store_true", help="do not estimate next results dates (confirmed dates only)")
    args = ap.parse_args()

    day = args.date or latest_date()
    if not day:
        sys.exit("No dated folder with fundamentals(.merged).csv under market_data/")
    m = enrich(day, args)
    front = [c for c in FRONT if c in m.columns]
    m = m[front + [c for c in m.columns if c not in front]]
    out = Path(args.out) if args.out else ROOT / day / "fundamentals_enriched.csv"
    full = m
    n = len(m)
    log.info("matched in equity list: %d/%d | with industry: %d | recent IPO: %d | ISIN mismatch: %d",
             int(m["matched_equity_list"].sum()), n, int(m["industry"].notna().sum()),
             int(m["recent_ipo"].fillna(False).sum()), int(m["isin_mismatch"].sum()))
    elig = m[m["rank_eligible"] == True] if "rank_eligible" in m.columns else m      # noqa: E712
    if len(elig):
        log.info("industry coverage of rank-eligible stocks: %d/%d (%.0f%%) | in Nifty 500: %d",
                 int(elig["industry"].notna().sum()), len(elig), 100 * elig["industry"].notna().mean(),
                 int(elig["in_nifty500"].sum()))
        if elig["industry"].notna().mean() < 0.9:
            log.info("-> add more NSE index lists (ind_*.csv, e.g. microcap/smallcap) or peer_overrides.csv for the rest")
    un = m.loc[~m["matched_equity_list"], "symbol"].tolist()
    if un:
        log.warning("not found in EQUITY_L (%d): %s%s", len(un), ", ".join(un[:10]), " ..." if len(un) > 10 else "")
    uncl = m.loc[m["peer_group"] == "Unclassified", "symbol"]
    if len(uncl):
        log.info("Unclassified peer group: %d symbols (add an ind_*.csv list or peer_overrides.csv)", len(uncl))
    small = m.groupby("peer_group")["peer_count"].first()
    small = small[(small < 5) & (small.index != "Unclassified")]
    if len(small):
        log.info("peer groups with fewer than 5 eligible symbols (peer median unreliable): %s", ", ".join(small.index[:8]))

    audit_cols = [c for c in AUDIT_COLS if c in full.columns]
    audit = full[["symbol"] + audit_cols]
    main_df = full.drop(columns=audit_cols)
    assert not main_df.columns.duplicated().any(), "duplicate column names"
    report_duplicate_columns(main_df)
    main_df.round(2).to_csv(out, index=False)
    audit_path = out.with_name(out.stem + "_audit.csv")
    audit.round(2).to_csv(audit_path, index=False)
    log.info("Saved %d rows, %d columns -> %s | audit (%d cols) -> %s", n, main_df.shape[1], out, len(audit_cols), audit_path)


if __name__ == "__main__":
    main()
