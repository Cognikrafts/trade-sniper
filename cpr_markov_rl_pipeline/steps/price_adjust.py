"""
DQ-03: daily EQ and BE prices (config series; the series column tells them apart) adjusted for splits, bonuses,
consolidations, rights issues and demergers, with every factor checked against the price move on its ex-date, and the DQ-04 review list of large unexplained moves.

How a factor is found (corporate_actions.csv subject text):
    Bonus a:b                                  a new shares for every b held     factor = b / (a + b)
    Face value split from Rs A to Rs B         (also the 2016 short form "Fv Splt Frm Rs A To Re B")   factor = B / A
    Consolidation from Re A to Rs B            factor = B / A (> 1)
    Rights a:b @ premium Rs X                  issue price S = face value + X, P = last close before the ex-date,
                                               factor = (b*P + a*S) / ((a + b) * P); 1 (skipped) when S >= P
    Demerger (no ratio in the text)            factor = ex-date close / last close, only inside
                                               market_implied.min..max_factor (approximate: includes the day's move)
    Bonus preference shares or debentures (NCRPS), rights without a price and plain "scheme of arrangement" are
    skipped and listed in actions_skipped.csv.
Prices before the applied date are multiplied by the product of all later factors; volumes are divided by it.

Check (the bhavcopy's PrvsClsgPric is NOT adjusted by NSE on ex-dates, so the market move is used instead):
    market_ratio = close on the first session on/after the ex-date / close on the stock's session before it
    confirmed          |ln(market_ratio / factor)| <= check.day_move and the factor is bigger than a normal move
    consistent         the same, but the factor is too small to tell apart from a normal day
    confirmed_shifted  the drop is on another session within check.search_sessions: applied on that session
    price_not_moved    no drop anywhere near: NOT applied (listed in actions_skipped.csv)
    confirmed_with_move  the factor plus a big move that day (up to check.max_move, one price band): applied
    mismatch           price moved, but not by the factor: applied as published, flagged for review
    no_check           no trade within check.max_gap_days around the ex-date: applied as published

Symbols: a stock keeps one symbol for its whole history: today's symbol, from symbol_map.csv plus the renames
listing_history.csv found from ISIN continuity. A rename only applies
to rows dated BEFORE its effective date, so a symbol NSE later gave to another company (DTIL: renamed 2010,
reused by Dhunseri Tea in 2016) is not merged with the renamed one. Corporate actions are matched by this symbol and
the ex-date, not by ISIN: a split or bonus issues a new ISIN while the actions file keeps the old one.

LEAKAGE: adj_* columns use factors from LATER ex-dates. Use them for returns, ratios and levels relative to recent
prices (CPR, ATR, % moves): these are unchanged by scaling. Do not use absolute adj_* prices or adj_volume as
point-in-time features (e.g. a "price > 50" filter); use the raw columns, which are as traded on that day.

Usage (from the cpr_markov_rl_pipeline folder):
    python steps/price_adjust.py

Outputs (root = data/prices):
    eq_daily_<year>.csv.gz   date, symbol (today's), traded_symbol, isin, series, open, high, low, close,
                             prev_close_nse, volume, value, trades, adj_factor, adj_open, adj_high, adj_low,
                             adj_close, adj_volume, ret (adjusted close-to-close vs the stock's previous row),
                             gap_days (calendar days since that row)
    adjustment_factors.csv   symbol, ex_date, applied_date, kind, ratio, factor, source (text | market),
                             market_ratio, check, gap_days, traded_symbol, subject
    actions_skipped.csv      price-relevant actions not applied, with the reason
    dq04_review.csv          adjusted daily moves above review.move with the reason found
                             (market_day: NIFTY 50 moved > review.market_move | after_gap: first
                             trade after > check.max_gap_days | unexplained) for manual review
    summary.json
"""
import argparse
import glob
import json
import logging
import os
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from nse_archive import later_actions  # noqa: E402

log = logging.getLogger("price_adjust")
HERE = Path(__file__).resolve().parents[1]

COLS = {"TradDt": "date", "TckrSymb": "traded_symbol", "ISIN": "isin", "SctySrs": "series", "OpnPric": "open",
        "HghPric": "high", "LwPric": "low", "ClsPric": "close", "PrvsClsgPric": "prev_close_nse",
        "TtlTradgVol": "volume", "TtlTrfVal": "value", "TtlNbOfTxsExctd": "trades"}

NUM = r"(\d+(?:\.\d+)?)"
RS = r"r[se]\.?\s*"
RE_BONUS = re.compile(r"bonus\s*(?:issue)?\s*-?\s*(\d+)\s*:\s*(\d+)", re.I)
RE_BONUS_NONEQ = re.compile(r"bonus\s*-?\s*(?:ncrps|debenture|preference|nc\s*rps)|ncrps|debenture", re.I)
RE_SPLIT = re.compile(r"(?:split|splt|sub-?division)[^/+]*?fro?m\s*" + RS + NUM + r"[^0-9]*?to\s*" + RS + NUM, re.I)
RE_RIGHTS = re.compile(r"rights?\s*(?:issue)?\s*-?\s*(\d+)\s*:\s*(\d+)\s*(?:fully paid up shares\s*)?(?:@|at)?\s*"
                       r"(?:prem(?:ium)?\s*" + RS + NUM + ")?", re.I)
RE_CONSOL = re.compile(r"consolidation[^/+]*?" + RS + NUM + r"[^0-9]*?to\s*" + RS + NUM, re.I)


def setup_logging(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    for h in (logging.StreamHandler(sys.stdout), logging.FileHandler(root / "price_adjust.log", encoding="utf-8")):
        h.setFormatter(fmt)
        log.addHandler(h)
    log.setLevel(logging.INFO)


# ---------------------------------------------------------------- symbols
class Canon:
    """Today's symbol for (symbol, date): follow renames whose effective date is after the date."""

    def __init__(self, sm: pd.DataFrame):
        sm = sm.dropna(subset=["old_symbol", "new_symbol", "effective_date"]).sort_values("effective_date")
        self.hops = {}
        for o, n, e in zip(sm["old_symbol"], sm["new_symbol"], sm["effective_date"]):
            if o != n:
                self.hops.setdefault(o, []).append((e, n))

    def one(self, sym: str, day: pd.Timestamp) -> str:
        seen = set()
        while sym in self.hops and sym not in seen:
            seen.add(sym)
            nxt = next((n for e, n in self.hops[sym] if day < e), None)   # first rename still ahead of this day
            if nxt is None:
                break
            sym = nxt
        return sym

    def frame(self, syms: pd.Series, days: pd.Series) -> pd.Series:
        """Vectorised over unique (symbol, date) pairs that need it."""
        out = syms.copy()
        need = syms.isin(self.hops.keys())
        if need.any():
            pairs = pd.DataFrame({"s": syms[need], "d": days[need]}).drop_duplicates()
            pairs["c"] = [self.one(s, d) for s, d in zip(pairs["s"], pairs["d"])]
            key = pd.MultiIndex.from_frame(pairs[["s", "d"]])
            m = pd.Series(pairs["c"].values, index=key)
            out[need] = m.reindex(pd.MultiIndex.from_arrays([syms[need], days[need]])).values
        return out


def renames(cfg) -> pd.DataFrame:
    """NSE's symbol changes plus the renames found only from ISIN continuity in listing_history.csv (NSE's
    symbolchange.csv misses some, e.g. PHILIPCARB -> PCBL, BURGERKING -> RBA): effective the day after the old
    symbol's last trade."""
    sm = pd.read_csv(HERE / cfg["symbol_map"], parse_dates=["effective_date"])[["old_symbol", "new_symbol",
                                                                               "effective_date"]]
    lh = pd.read_csv(HERE / cfg["listing_history"], parse_dates=["last_date"])
    x = lh[lh["status"].eq("renamed") & lh["new_symbol"].notna() & ~lh["symbol"].isin(sm["old_symbol"])]
    x = pd.DataFrame({"old_symbol": x["symbol"], "new_symbol": x["new_symbol"],
                      "effective_date": x["last_date"] + pd.Timedelta(days=1)})
    log.info("renames: %d from symbol_map + %d from listing_history (ISIN continuity)", len(sm), len(x))
    return pd.concat([sm, x], ignore_index=True)


# ---------------------------------------------------------------- actions
def classify(subject: str):
    """-> list of (kind, ratio_text, factor or None) found in one action's text. Rights: factor None, ratio_text
    "a:b@premium" (the factor needs the last close: see rights_factor)."""
    s = " ".join(str(subject).split())
    out = []
    if RE_BONUS.search(s) and not RE_BONUS_NONEQ.search(s):
        a, b = (int(x) for x in RE_BONUS.search(s).groups())
        if a > 0 and b > 0:
            out.append(("bonus", f"{a}:{b}", b / (a + b)))
    elif RE_BONUS_NONEQ.search(s):
        out.append(("bonus_non_equity", "", None))
    m = RE_SPLIT.search(s)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        if a > 0 and b > 0 and b != a:
            out.append(("split", f"{m.group(1)}->{m.group(2)}", b / a))
    elif re.search(r"split|splt|sub-?div", s, re.I):
        out.append(("split_unparsed", "", None))
    m = RE_CONSOL.search(s)
    if m:
        a, b = float(m.group(1)), float(m.group(2))
        if a > 0 and b > 0 and b != a:
            out.append(("consolidation", f"{m.group(1)}->{m.group(2)}", b / a))
    if re.search(r"capital\s+reduc", s, re.I):
        out.append(("capital_reduction", "", None))
    if re.search(r"\brights?\b", s, re.I):
        m = RE_RIGHTS.search(s)
        if m and m.group(3) is not None:
            out.append(("rights", f"{m.group(1)}:{m.group(2)}@{m.group(3)}", None))
        else:
            out.append(("rights_no_price", "", None))
    if re.search(r"demerg", s, re.I):
        out.append(("demerger", "", None))
    elif re.search(r"arr?angement", s, re.I) and not out:
        out.append(("arrangement", "", None))
    return out


def load_actions(cfg, canon: Canon) -> pd.DataFrame:
    ca = pd.read_csv(HERE / cfg["corporate_actions"], dtype=str)
    ca = ca[ca["series"].str.strip().isin(cfg["action_series"])]
    ca["ex_date"] = pd.to_datetime(ca["exDate"].str.strip(), format="%d-%b-%Y", errors="coerce")
    ca = ca.dropna(subset=["ex_date"])
    ca["symbol"] = ca["symbol"].str.strip()
    # price-changing ones published since the website copy was fetched (NSE's daily bulletin)
    late = later_actions((HERE / cfg["corporate_actions"]).parent, ca[[bool(classify(s)) for s in ca["subject"]]])
    ca = pd.concat([ca, late], ignore_index=True) if len(late) else ca
    rows = []
    for sym, ex, subj, isin, fv in zip(ca["symbol"].str.strip(), ca["ex_date"], ca["subject"], ca["isin"],
                                       pd.to_numeric(ca["faceVal"], errors="coerce")):
        for kind, ratio, f in classify(subj):
            rows.append(dict(traded_symbol=sym, ex_date=ex, kind=kind, ratio=ratio, factor=f,
                             subject=" ".join(str(subj).split()), isin_actions=isin, face=fv))
    a = pd.DataFrame(rows)
    a["symbol"] = canon.frame(a["traded_symbol"], a["ex_date"])
    # the same action is often published twice (revised purpose): keep one per symbol, date, kind and ratio
    return a.drop_duplicates(["symbol", "ex_date", "kind", "ratio"]).reset_index(drop=True)


# ---------------------------------------------------------------- prices
def load_bhavcopy(cfg) -> pd.DataFrame:
    files = sorted(glob.glob(str(HERE / cfg["bhavcopy_dir"] / "*.csv")))
    parts = []
    for i, f in enumerate(files, 1):
        d = pd.read_csv(f, usecols=list(COLS), dtype={"TckrSymb": str, "SctySrs": str, "ISIN": str})
        d = d[d["SctySrs"].str.strip().isin(cfg["series"])]
        parts.append(d)
        if i % 500 == 0:
            log.info("read %d/%d bhavcopies", i, len(files))
    b = pd.concat(parts, ignore_index=True).rename(columns=COLS)
    b["date"] = pd.to_datetime(b["date"])
    for c in ("traded_symbol", "series", "isin"):
        b[c] = b[c].str.strip()
    log.info("%d files, %d rows (%s), %s .. %s", len(files), len(b), "/".join(cfg["series"]),
             b["date"].min().date(), b["date"].max().date())
    return b


def market_check(keys: pd.DataFrame, px: pd.DataFrame, cfg) -> pd.DataFrame:
    """For each (symbol, ex_date): the first row on/after the ex-date and the row before it.
    market_ratio = ex_close / last_close (raw prices)."""
    p = px[["symbol", "date", "close"]].sort_values(["symbol", "date"]).reset_index(drop=True)
    p["last_close"] = p.groupby("symbol")["close"].shift()
    p["last_date"] = p.groupby("symbol")["date"].shift()
    k = keys[["symbol", "ex_date"]].drop_duplicates().sort_values("ex_date")
    m = pd.merge_asof(k, p.sort_values("date"), left_on="ex_date", right_on="date", by="symbol",
                      direction="forward")
    m["gap_days"] = (m["date"] - m["last_date"]).dt.days
    mx = cfg["check"]["max_gap_days"]
    ok = m["last_close"].gt(0) & m["gap_days"].le(mx) & (m["date"] - m["ex_date"]).dt.days.le(mx)
    m["market_ratio"] = np.where(ok, m["close"] / m["last_close"], np.nan)
    m["last_close"] = np.where(ok, m["last_close"], np.nan)
    return m[["symbol", "ex_date", "market_ratio", "last_close", "gap_days"]]


def rights_factor(ratio: str, face: float, last_close: float) -> float:
    """Theoretical ex-rights price / cum price. a new shares for every b held at face + premium."""
    ab, prem = ratio.split("@")
    a, b = (float(x) for x in ab.split(":"))
    issue = (face if face == face else 0.0) + float(prem)
    if not (last_close > 0) or issue >= last_close or a <= 0 or b <= 0:
        return 1.0                                     # out of the money: no price effect
    return (b * last_close + a * issue) / (a + b) / last_close


def shifted_drop(sym, ex, f, px_by_sym, n, day_move):
    """Session (within n sessions of the ex-date) whose raw close-to-close ratio matches the factor."""
    g = px_by_sym.get(sym)
    if g is None:
        return None
    i = g["date"].searchsorted(ex)
    best = None
    for j in range(max(1, i - n), min(len(g), i + n + 1)):
        r = g["close"].iat[j] / g["close"].iat[j - 1]
        d = abs(np.log(r / f))
        if d <= day_move and (best is None or d < best[1]):
            best = (g["date"].iat[j], d)
    return best[0] if best else None


def build_factors(acts: pd.DataFrame, px: pd.DataFrame, cfg):
    acts = acts.merge(market_check(acts, px, cfg), on=["symbol", "ex_date"], how="left")
    c = cfg["check"]
    tol = c["day_move"]
    # rights: factor from the issue price and the last close before the ex-date
    r = acts["kind"].eq("rights")
    acts.loc[r, "factor"] = [rights_factor(q, fv, lc) if lc == lc else np.nan
                             for q, fv, lc in zip(acts.loc[r, "ratio"], acts.loc[r, "face"], acts.loc[r, "last_close"])]
    acts.loc[r & acts["factor"].eq(1.0), "kind"] = "rights_out_of_money"
    acts.loc[acts["kind"].eq("rights_out_of_money"), "factor"] = np.nan

    known = acts[acts["factor"].notna()].copy()
    known["source"] = "text"
    day = known.groupby(["symbol", "ex_date"])["factor"].prod().rename("day_factor")
    known = known.join(day, on=["symbol", "ex_date"])
    lr = np.log(known["market_ratio"] / known["day_factor"]).abs()
    lm = np.log(known["market_ratio"]).abs()
    lf = np.log(known["day_factor"]).abs()
    known["check"] = np.select(
        [known["market_ratio"].isna(), lr.le(tol) & lf.gt(tol), lr.le(tol), lm.le(tol) & lf.gt(tol),
         lr.le(np.log(1 + c["max_move"])) & lr.lt(lm)],
        ["no_check", "confirmed", "consistent", "price_not_moved", "confirmed_with_move"], default="mismatch")

    # mismatch / not moved: is the drop a few sessions away (ex-date published wrong)?
    by = {s: g[["date", "close"]].reset_index(drop=True)
          for s, g in px[px["symbol"].isin(known["symbol"])].sort_values("date").groupby("symbol")}
    known["applied_date"] = known["ex_date"]
    bad = known["check"].isin(["mismatch", "price_not_moved"])
    moved = []
    for i in known.index[bad]:
        d = shifted_drop(known.at[i, "symbol"], known.at[i, "ex_date"], known.at[i, "day_factor"], by,
                         c["search_sessions"], tol)
        if d is not None and d != known.at[i, "ex_date"]:
            moved.append((i, d))
    for i, d in moved:
        known.at[i, "applied_date"] = d
        known.at[i, "check"] = "confirmed_shifted"

    # demergers: the ex-date price ratio, when in range and no ratio action explains the day
    mi = cfg["market_implied"]
    other = acts[acts["factor"].isna()].copy()
    explained = set(zip(known["symbol"], known["ex_date"]))
    same_day = pd.Series([(s_, d_) in explained for s_, d_ in zip(other["symbol"], other["ex_date"])],
                         index=other.index, dtype=bool)
    use = other["kind"].isin(mi["kinds"]) & other["market_ratio"].between(mi["min_factor"], mi["max_factor"]) & ~same_day
    implied = other[use].drop_duplicates(["symbol", "ex_date"]).copy()
    implied["factor"], implied["source"], implied["check"] = implied["market_ratio"], "market", "market_implied"
    implied["applied_date"] = implied["ex_date"]

    skipped = other[~other.index.isin(implied.index)].copy()
    skipped["reason"] = np.select(
        [skipped["kind"].eq("rights_out_of_money"),
         (skipped["kind"].isin(mi["kinds"]) | skipped["kind"].eq("rights")) & skipped["market_ratio"].isna(),
         skipped["kind"].isin(mi["kinds"]), same_day.reindex(skipped.index, fill_value=False)],
        ["rights issue price at or above the last close: no price effect",
         "no trade near the ex-date", "ex-date price ratio outside market_implied range (no visible drop)",
         "same-day ratio action already applied"],
        default="no ratio in the text (" + skipped["kind"] + ")")
    drop = known["check"].eq("price_not_moved")
    if drop.any():
        s_ = known[drop].copy()
        s_["reason"] = "price did not move by the factor on or near the ex-date (not applied)"
        skipped = pd.concat([skipped, s_], ignore_index=True)
        known = known[~drop]
    f = pd.concat([known, implied], ignore_index=True)
    cols = ["symbol", "ex_date", "applied_date", "kind", "ratio", "factor", "source", "market_ratio", "check",
            "gap_days", "traded_symbol", "subject"]
    return f[cols].sort_values(["symbol", "ex_date"]).reset_index(drop=True), \
        skipped[["symbol", "ex_date", "kind", "ratio", "market_ratio", "reason", "traded_symbol", "subject"]] \
        .sort_values(["symbol", "ex_date"]).reset_index(drop=True)


def apply(px: pd.DataFrame, f: pd.DataFrame) -> pd.DataFrame:
    """adj_factor(row) = product of the factors whose applied date (the ex-date, or the session the drop really
    happened when check = confirmed_shifted) is after the row date (same symbol)."""
    g = f.groupby(["symbol", "applied_date"])["factor"].prod().reset_index() \
        .rename(columns={"applied_date": "ex_date"}).sort_values(["symbol", "ex_date"])
    g["suffix"] = g.iloc[::-1].groupby("symbol")["factor"].cumprod().iloc[::-1]
    px = px.sort_values("date")
    m = pd.merge_asof(px, g[["symbol", "ex_date", "suffix"]].sort_values("ex_date"), left_on="date",
                      right_on="ex_date", by="symbol", direction="forward", allow_exact_matches=False)
    m["adj_factor"] = m["suffix"].fillna(1.0)
    for c in ("open", "high", "low", "close"):
        m["adj_" + c] = (m[c] * m["adj_factor"]).round(4)
    m["adj_volume"] = (m["volume"] / m["adj_factor"]).round(0)
    m = m.drop(columns=["ex_date", "suffix"]).sort_values(["symbol", "date"]).reset_index(drop=True)
    prev = m.groupby("symbol")["adj_close"].shift()
    m["ret"] = (m["adj_close"] / prev - 1).round(6)
    m["gap_days"] = (m["date"] - m.groupby("symbol")["date"].shift()).dt.days
    return m


def review(m: pd.DataFrame, f: pd.DataFrame, cfg) -> pd.DataFrame:
    r = cfg["review"]
    big = m[m["ret"].abs() > r["move"]].copy()
    n50 = pd.read_csv(HERE / cfg["index_close"], usecols=["date", "close"], parse_dates=["date"])
    n50["mkt"] = n50["close"].pct_change()
    big = big.merge(n50[["date", "mkt"]], on="date", how="left")
    raw_prev = m.groupby("symbol")["close"].shift()
    big = big.merge(pd.DataFrame({"symbol": m["symbol"], "date": m["date"], "raw_prev": raw_prev}),
                    on=["symbol", "date"], how="left")
    big["reason"] = np.select(
        [big["gap_days"] > cfg["check"]["max_gap_days"], big["mkt"].abs() > r["market_move"]],
        ["after_gap", "market_day"], default="unexplained")
    return big[["date", "symbol", "traded_symbol", "raw_prev", "close", "ret", "gap_days", "mkt",
                "reason"]].sort_values(["reason", "date"])


def in_effect(acts: pd.DataFrame, last: pd.Timestamp) -> pd.DataFrame:
    """Only actions whose ex-date has traded. NSE announces splits weeks ahead: applied early, one would put the
    stock's current levels (CPR, entry, stop) at a fraction of the price it still trades at."""
    ahead = acts["ex_date"] > last
    if ahead.any():
        log.info("%d announced actions have a later ex-date than %s: not applied yet", ahead.sum(), last.date())
    return acts[~ahead]


def write_year(part: pd.DataFrame, out: Path):
    tmp = out.with_name(out.name + ".tmp")
    part.to_csv(tmp, index=False, date_format="%Y-%m-%d", float_format="%.6g",
                compression={"method": "gzip", "compresslevel": 4})     # the default, 9, takes 1.7x as long
    tmp.replace(out)                                    # a stopped run never leaves half a file


def write_years(m: pd.DataFrame, root: Path):
    """eq_daily_<year>.csv.gz for the years whose rows changed since they were last written: on most days only the
    newest. Compressing is the slow part, so a PC with cores to spare does four at a time (each holds a copy)."""
    state = root / "written.json"
    old = json.loads(state.read_text(encoding="utf-8")) if state.exists() else {}
    new, jobs = {}, []
    ex = ProcessPoolExecutor(4) if (os.cpu_count() or 1) >= 8 and sys.platform == "win32" else None
    try:
        for y, part in m.groupby(m["date"].dt.year):
            out = root / f"eq_daily_{y}.csv.gz"
            new[str(y)] = f"{len(part)}-{int(pd.util.hash_pandas_object(part, index=False).sum())}"
            if old.get(str(y)) == new[str(y)] and out.exists():
                continue
            log.info("%s: %d rows, %d symbols", out.name, len(part), part["symbol"].nunique())
            jobs.append(ex.submit(write_year, part, out)) if ex else write_year(part, out)
        for j in jobs:
            j.result()
    finally:
        if ex:
            ex.shutdown()
    state.write_text(json.dumps(new, indent=1), encoding="utf-8")


def run(cfg, args):
    root = (HERE / cfg["root"]).resolve()
    setup_logging(root)
    canon = Canon(renames(cfg))
    px = load_bhavcopy(cfg)
    px["symbol"] = canon.frame(px["traded_symbol"], px["date"])
    for c in ("traded_symbol", "series", "isin"):       # only carried along from here on: a third of the memory
        px[c] = px[c].astype("category")
    dup = px.duplicated(["symbol", "date"], keep=False)
    if dup.any():
        log.warning("%d rows share a symbol and date after renaming (kept the one with more volume): %s",
                    dup.sum(), sorted(px.loc[dup, "symbol"].unique())[:10])
        px = px.sort_values("volume").drop_duplicates(["symbol", "date"], keep="last")
    acts = in_effect(load_actions(cfg, canon), px["date"].max())
    f, skipped = build_factors(acts, px, cfg)
    f.to_csv(root / "adjustment_factors.csv", index=False, float_format="%.6g")
    skipped.to_csv(root / "actions_skipped.csv", index=False, float_format="%.6g")
    log.info("factors: %d applied %s | skipped %d %s", len(f), f["check"].value_counts().to_dict(), len(skipped),
             skipped["reason"].value_counts().to_dict())
    m = apply(px, f)
    del px
    cols = ["date", "symbol", "traded_symbol", "isin", "series", "open", "high", "low", "close", "prev_close_nse",
            "volume", "value", "trades", "adj_factor", "adj_open", "adj_high", "adj_low", "adj_close", "adj_volume",
            "ret", "gap_days"]
    m = m[cols]
    write_years(m, root)
    rv = review(m, f, cfg)
    rv.to_csv(root / "dq04_review.csv", index=False, date_format="%Y-%m-%d", float_format="%.6g")
    summary = dict(rows=len(m), symbols=int(m["symbol"].nunique()), first=str(m["date"].min().date()),
                   last=str(m["date"].max().date()), factors=len(f),
                   factor_check=f["check"].value_counts().to_dict(), skipped=skipped["reason"].value_counts().to_dict(),
                   review=rv["reason"].value_counts().to_dict(), rows_adjusted=int((m["adj_factor"] != 1).sum()))
    (root / "summary.json").write_text(json.dumps(summary, indent=2))
    log.info("=== done: %s", summary)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="DQ-03 split/bonus price adjustment of the daily bhavcopy")
    ap.add_argument("--config", default=str(HERE / "config" / "price_adjust.yaml"))
    a = ap.parse_args()
    with open(a.config, encoding="utf-8") as fh:
        run(yaml.safe_load(fh), a)
