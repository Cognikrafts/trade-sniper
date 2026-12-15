"""
Stage 1 of critic_readme.md: the scoring equation (fixed rules, same result every run) -> Top 15.

Usage (run from the folder that contains market_data/):
    python stage1_equation.py --date 2026-12-09 --config selection.yaml --ranking-config ranking.yaml
    python stage1_equation.py ... --explain INFY        # every number behind one stock's score

Inputs (market_data/<date>/ unless noted)
    fundamentals_enriched.csv            merge_reference.py (fundamentals, peer group, pledge, results dates)
    fundamentals_merged_audit.csv        second P/E source (Tapetide quote P/E) for c_src
    technical_ranking.csv                technical_fetch.py (technical_score, 200-day average, 3-month return)
    history_metrics.csv                  history_metrics.py (60-day liquidity/volatility, own-history P/E)
    news_articles.csv                    news_fetch.py (optional)
    market_data/<day>/large_deals/       bulk + block deals of the last 30 days (nse_scraper.py, optional)
    market_data/raw/tapetide/<day>/      cached Tapetide statements (3-year and 8-quarter metrics)
    market_data/<date>/surveillance/     ASM/GSM lists + price-band changes (nse_scraper.py page 'surveillance')
    market_data/<earlier day>/stage1_top15.csv   previous run's Top 15, for the buffer rule and days_in_top15
    market_data/<date>/market_regime_today.json  macro_regime.py: regime label (weights), signal s (X beta_fit)
    market_data/<date>/global/global_indices.csv global_indices.py: world indices for X global_link
    market_data/<date>/momentum_rank.csv         momentum_rank.py: pillar P (price momentum percentile across all
                                                 liquid NSE stocks) and the avoid gate (optional)
    market_data/<earlier day>/stage1_scores.csv  earlier scores, for the Fresh list (score change)
Outputs (market_data/<date>/)
    stage1_scores.csv       every stock: gates, pillar scores, C, R, S_final, model_rank, raw inputs
    stage1_top15.csv        the selection, in the `selection` format of stock_selection.py (slot, source=EQUATION)
    stage1_fresh.csv        up to 5 gate-passing stocks outside the Top 15 whose score rose most (selection.yaml fresh)
    stage1_pool.csv         stocks that passed the gates but are not in the Top 15 (Stage 2 picks from ranks 16-80)
    stage1_data_gaps.csv    which inputs were missing or partial, and how many stocks each covered

The P/E is the one rank_stocks.py uses (close / TTM EPS with flagged one-offs removed), so both rankings agree.
"""
import argparse
import glob
import json
import logging
import math
import re
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rank_stocks  # noqa: E402  (same P/E, PEG and D/E basis as the fundamental ranking)

ROOT = Path("market_data")
log = logging.getLogger("stage1")


def num(df, c):
    return pd.to_numeric(df[c], errors="coerce") if c in df.columns else pd.Series(np.nan, index=df.index)


def read_csv(path: Path, required=True):
    if path.exists():
        return pd.read_csv(path)
    if required:
        sys.exit(f"Missing input: {path}")
    return None


# =============================================================== 1. statement-derived metrics (Tapetide cache)
def raw_file(symbol, section):
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", symbol)
    hits = sorted((ROOT / "raw" / "tapetide").glob(f"*/{safe}__fin_{section}.json"), key=lambda p: p.parent.name)
    return hits[-1] if hits else None


def rows_of(symbol, section):
    p = raw_file(symbol, section)
    if p is None:
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))["data"][0].get("data") or {}
    except (ValueError, KeyError, IndexError, TypeError):
        return {}


def row(rows, pattern):
    k = next((k for k in rows if re.search(pattern, k, re.I)), None)
    out = []
    for period, v in (rows.get(k) or {}).items():
        if str(period).upper() == "TTM":
            continue
        try:
            out.append((pd.Timestamp(f"01 {period}") + pd.offsets.MonthEnd(0), float(v)))
        except (TypeError, ValueError):
            continue
    return sorted(out)


def march(series):
    return [(d, v) for d, v in series if d.month == 3]


def statement_metrics(symbol):
    pl, bs, cf, ra, q = (rows_of(symbol, s) for s in ("profit_loss", "balance_sheet", "cash_flow", "ratios", "quarterly"))
    m = {}
    roce = [v for _, v in row(ra, r"^roce")][-3:]
    m["roce_3y"] = float(np.mean(roce)) if len(roce) == 3 else np.nan
    pat_fy = [v for _, v in march(row(pl, r"^net profit"))]
    cfo_fy = [v for _, v in march(row(cf, r"operating activit"))]
    m["cfo_pat_3y"] = (sum(cfo_fy[-3:]) / sum(pat_fy[-3:])) if len(pat_fy) >= 3 and len(cfo_fy) >= 3 \
        and sum(pat_fy[-3:]) > 0 else np.nan
    m["pat_cagr_3y"] = ((pat_fy[-1] / pat_fy[-4]) ** (1 / 3) - 1) * 100 \
        if len(pat_fy) >= 4 and pat_fy[-1] > 0 and pat_fy[-4] > 0 else np.nan
    eq, res, debt = (dict(march(row(bs, p))) for p in (r"^equity capital|share capital", r"^reserves", r"^borrowings"))
    de = {d: debt[d] / (eq[d] + res.get(d, 0)) for d in debt if d in eq and (eq[d] + res.get(d, 0)) > 0}
    ds = sorted(de)
    m["de_change"] = de[ds[-1]] - de[ds[-2]] if len(ds) >= 2 else np.nan
    ta = [v for _, v in march(row(bs, r"^total assets|^total liabilities$"))]
    m["roa"] = pat_fy[-1] / ((ta[-1] + ta[-2]) / 2) * 100 if pat_fy and len(ta) >= 2 and ta[-1] + ta[-2] > 0 else np.nan
    opm = [v for _, v in row(q, r"^opm")][-8:]
    m["margin_slope_8q"] = float(np.polyfit(range(len(opm)), opm, 1)[0]) if len(opm) >= 6 else np.nan
    npq = row(q, r"^net profit")
    vals = [v for _, v in npq]
    yoy = [(vals[i] / vals[i - 4] - 1) * 100 for i in range(4, len(vals)) if vals[i - 4] > 0][-8:]
    yoy = list(np.clip(yoy, -100, 300))
    m["pat_yoy_median_8q"] = float(np.median(yoy)) if len(yoy) >= 4 else np.nan
    m["consistency_8q"] = float(np.mean([y > 0 for y in yoy])) if len(yoy) >= 4 else np.nan
    m["yoy_quarters"] = len(yoy)
    m["latest_quarter_end"] = npq[-1][0] if npq else pd.NaT
    m["has_statements"] = bool(pl or q)
    return m


# =============================================================== 2. other inputs
def surveillance_symbols(day, cfg):
    """Symbols on ASM/GSM from market_data/<day>/surveillance/ (nse_scraper.py). If that day's files are missing,
    the newest earlier day within max_age_days is used. Returns (symbols -> list name, folder used) or (None, None)."""
    sc = cfg["gates"]["surveillance"]
    for folder in sorted((p for p in ROOT.glob(f"*/{sc['dir']}") if p.parent.name <= day), reverse=True):
        try:
            age = (date.fromisoformat(day) - date.fromisoformat(folder.parent.name)).days
        except ValueError:
            continue
        if age > sc["max_age_days"]:
            break
        files = [folder / f for f in sc["files"] if (folder / f).exists()]
        if not files:
            continue
        syms = {}
        for f in files:
            t = pd.read_csv(f, dtype=str)
            col = next((c for c in t.columns if c.lower() == "symbol"), None)
            for s in (t[col].astype(str).str.strip().str.upper() if col else []):
                syms.setdefault(s, []).append(f.stem)
        return syms, f"{folder.parent.name} ({', '.join(f.stem for f in files)})"
    return None, None


def band_cuts(day, cfg):
    """Price-band (circuit) cuts in the last N days from price_band_changes.csv -> symbol: 'DD-MON-YYYY 20->5'."""
    sc = cfg["gates"]["surveillance"]
    f = ROOT / day / sc["dir"] / "price_band_changes.csv"
    if not f.exists():
        return {}
    t = pd.read_csv(f, dtype=str)
    t["d"] = pd.to_datetime(t["effectiveDate"], format="%d-%b-%Y", errors="coerce")
    fr, to = pd.to_numeric(t["fromPriceBand"], errors="coerce"), pd.to_numeric(t["toPriceBand"], errors="coerce")
    t = t[(to < fr) & (t["d"] > pd.Timestamp(day) - pd.Timedelta(days=sc["band_cut_days"]))].sort_values("d")
    return (t["effectiveDate"] + " " + t["fromPriceBand"] + "->" + t["toPriceBand"]).groupby(
        t["symbol"].str.upper()).agg("; ".join).to_dict()


def news_raw(day, cfg, symbols):
    p = ROOT / day / "news_articles.csv"
    if not p.exists():
        return pd.Series(0.0, index=symbols), 0
    n = pd.read_csv(p)
    n["symbol"] = n["symbol"].astype(str).str.upper()
    run_end = pd.Timestamp(day) + pd.Timedelta(days=1)
    age = (run_end - pd.to_datetime(n["published_at"], errors="coerce")).dt.total_seconds() / 86400
    lam = math.log(2) / cfg["news"]["half_life_days"]
    mat = cfg["news"]["materiality"]
    m = n["tags"].fillna("").astype(str).map(
        lambda t: max([mat.get(x, mat["default"]) for x in t.split(";") if x] or [mat["default"]]))
    n["contrib"] = pd.to_numeric(n["sentiment"], errors="coerce").fillna(0) * m * np.exp(-lam * age.clip(lower=0))
    s = n.groupby("symbol")["contrib"].sum()
    return s.reindex(symbols).fillna(0.0), int(n["symbol"].nunique())


def net_selling_pct(day, days, shares):
    """Net shares sold in bulk + block deals over `days` calendar days, as % of shares outstanding."""
    end, start = pd.Timestamp(day), pd.Timestamp(day) - pd.Timedelta(days=days)
    frames, folders = [], set()
    for f in glob.glob(str(ROOT / "*" / "large_deals" / "*_deals.csv")):
        if "short" in Path(f).name:
            continue
        t = pd.read_csv(f, dtype=str)
        t.columns = [re.sub(r"\s+", " ", c).strip().upper() for c in t.columns]
        need = {"DATE", "SYMBOL", "BUY/SELL", "VOLUME"}
        if not need <= set(t.columns):
            continue
        t["DATE"] = pd.to_datetime(t["DATE"].str.strip(), format="%d-%b-%Y", errors="coerce")
        t = t[(t["DATE"] > start) & (t["DATE"] <= end)]
        frames.append(t)
        folders.add(Path(f).parent.parent.name)
    if not frames:
        return pd.Series(dtype=float), 0
    t = pd.concat(frames).drop_duplicates()
    t["qty"] = pd.to_numeric(t["VOLUME"].str.replace(",", ""), errors="coerce")
    t["sign"] = np.where(t["BUY/SELL"].str.strip().str.upper().str.startswith("S"), 1, -1)
    net = (t["qty"] * t["sign"]).groupby(t["SYMBOL"].str.strip().str.upper()).sum()
    return (net / shares.reindex(net.index) * 100), len(folders)


def load_regime(day, cfg):
    """market_regime_today.json from macro_regime.py, or None."""
    rc = cfg.get("regime") or {}
    p = ROOT / day / rc.get("file", "market_regime_today.json")
    if not rc.get("enabled", False) or not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except ValueError:
        return None


def load_global(day):
    p = ROOT / day / "global" / "global_indices.csv"
    return pd.read_csv(p).set_index("key") if p.exists() else None


def global_link(sector, glob_df, reg, mc):
    """Per stock: score of the world indices its sector is tied to (sector_map), else the overall global sub-score."""
    gl = mc["global_link"]
    overall = ((reg or {}).get("sub_scores") or {}).get("global")
    if glob_df is None:
        return pd.Series(np.nan, index=sector.index)
    def idx_score(k):
        if k not in glob_df.index:
            return np.nan
        r = glob_df.loc[k]
        day_s = 50 + 50 * np.clip(r["change_pct"] / gl["day_full_scale_pct"], -1, 1)
        wk_s = 50 + 50 * np.clip(r["week_change_pct"] / gl["week_full_scale_pct"], -1, 1)
        return gl["blend"]["day"] * day_s + gl["blend"]["week"] * wk_s
    by_sector = {s: np.nanmean([idx_score(k) for k in keys]) for s, keys in gl["sector_map"].items()}
    return sector.map(lambda s: by_sector.get(s, overall if overall is not None else np.nan)).astype(float)


def score_history(day, n):
    """The last n earlier stage1_scores.csv files, newest first: [(day, DataFrame indexed by symbol)]."""
    files = sorted((p for p in ROOT.glob("*/stage1_scores.csv") if p.parent.name < day), key=lambda p: p.parent.name)
    out = []
    for p in reversed(files[-n:]):
        t = pd.read_csv(p)
        out.append((p.parent.name, t.set_index(t["symbol"].astype(str).str.upper())))
    return out


def top15_streak(day, symbols):
    """Consecutive earlier sessions (most recent first) each symbol was in stage1_top15.csv, + 1 for today."""
    files = sorted((p for p in ROOT.glob("*/stage1_top15.csv") if p.parent.name < day), key=lambda p: p.parent.name)
    lists = [set(pd.read_csv(p)["symbol"].astype(str).str.upper()) for p in reversed(files)]
    out = {}
    for s in symbols:
        n = 1
        for l in lists:
            if s not in l:
                break
            n += 1
        out[s] = n
    return out


def previous_fresh(day, n):
    files = sorted((p for p in ROOT.glob("*/stage1_fresh.csv") if p.parent.name < day), key=lambda p: p.parent.name)
    return set().union(*[set(pd.read_csv(p)["symbol"].astype(str).str.upper()) for p in files[-n:]]) if n and files else set()


def previous_top(day):
    prev = sorted(p for p in ROOT.glob("*/stage1_top15.csv") if p.parent.name < day)
    if not prev:
        return [], None
    return pd.read_csv(prev[-1])["symbol"].astype(str).str.upper().tolist(), prev[-1].parent.name


# =============================================================== 3. normalisation
def P(x, sector, pool, ncfg, lower=False):
    """0-100 percentile within sector (or among all gate-passing stocks for small/unclassified sectors)."""
    x = pd.to_numeric(x, errors="coerce").where(pool)
    v = x.dropna()
    out = pd.Series(np.nan, index=x.index)
    if v.empty:
        return out
    lo, hi = np.percentile(v, ncfg["winsor"])
    x = x.clip(lo, hi)

    def pct(s):
        n = s.notna().sum()
        if n == 1:
            return s.where(s.isna(), 50.0)
        return 100 * (s.rank(method="average") - 1) / (n - 1)

    universe = pct(x)
    sizes = x.groupby(sector).transform("count")
    by_sector = x.groupby(sector).transform(pct)
    use_sector = (sizes >= ncfg["min_sector_size"]) & ~sector.isin(ncfg["universe_sectors"])
    out = by_sector.where(use_sector, universe).where(x.notna())
    return 100 - out if lower else out


def blend(parts: dict, weights: dict):
    """Weighted average over the terms that have data; NaN where none has."""
    num_ = sum(parts[k].fillna(0) * w for k, w in weights.items() if w and k in parts)
    den = sum(parts[k].notna() * w for k, w in weights.items() if w and k in parts)
    return num_ / den.replace(0, np.nan)


# =============================================================== 4. the equation
def score(day, cfg, rcfg):
    D = ROOT / day
    enr = read_csv(D / "fundamentals_enriched.csv")
    d = rank_stocks.prepare(enr, rcfg)                       # pe_used, eps_used, peg_v, de_v, pb_v, ev_ebitda_v ...
    d = d.set_index("symbol", drop=False).rename_axis(None)
    d["sector"] = d["peer_group"].fillna("Unclassified").astype(str)

    aud = read_csv(D / "fundamentals_merged_audit.csv", required=False)
    if aud is not None:
        d["pe_api"] = num(aud.set_index(aud["symbol"].astype(str).str.upper()), "pe_api").reindex(d.index)
    tech = read_csv(D / "technical_ranking.csv", required=False)
    if tech is not None:
        tech = tech.set_index(tech["symbol"].astype(str).str.upper())
        for c in ("technical_score", "dist_sma200_pct", "ret_3m_pct"):
            d["t_" + c] = num(tech, c).reindex(d.index)
    hist = read_csv(D / "history_metrics.csv", required=False)
    if hist is not None:
        hist = hist.set_index(hist["symbol"].astype(str).str.upper())
        for c in ("hm_turnover_med_60d_cr", "hm_vol_60d_pct", "hm_pe_percentile_hist", "hm_pe_hist_days", "hm_beta_1y"):
            d[c] = num(hist, c).reindex(d.index)
    mom = read_csv(D / "momentum_rank.csv", required=False)
    if mom is not None:
        mom = mom.set_index(mom["symbol"].astype(str).str.upper())
        d["mom_pct"] = num(mom, "mom_pct").reindex(d.index)
        d["mom_rank"] = num(mom, "mom_rank").reindex(d.index)
        d["mom_avoid"] = mom["avoid"].astype(str).str.lower().isin(["true", "1"]).reindex(d.index).fillna(False)
        d["mom_avoid_reason"] = mom["avoid_reason"].reindex(d.index).fillna("")
    st = pd.DataFrame({s: statement_metrics(s) for s in d.index}).T
    for c in st.columns:
        d[c] = st[c]
    for c in ("roce_3y", "cfo_pat_3y", "pat_cagr_3y", "de_change", "roa", "margin_slope_8q", "pat_yoy_median_8q",
              "consistency_8q", "yoy_quarters"):
        d[c] = pd.to_numeric(d[c], errors="coerce")
    fin = d["is_fin"]

    # ---- 3.1 hard gates
    g = cfg["gates"]
    surv, surv_src = surveillance_symbols(day, cfg)
    d["surveillance"] = d.index.map(lambda x: ", ".join(surv.get(x, [])) if surv else "")
    d["band_cuts_recent"] = d.index.map(band_cuts(day, cfg)).fillna("")
    liq = num(d, "hm_turnover_med_60d_cr")
    liq_src = np.where(liq.notna(), "60d median", "20d average (no history_metrics)")
    liq = liq.fillna(num(d, "avg_traded_value_20d_cr"))
    reasons = pd.Series([[] for _ in d.index], index=d.index)
    def fail(mask, text):
        for s in d.index[mask.fillna(False)]:
            reasons[s].append(text(s) if callable(text) else text)
    if g.get("require_rank_eligible", True):
        fail(~d["eligible"], lambda s: "not eligible: " + str(d.at[s, "exclude_reason"])[:60])
    if surv is not None:
        fail(d.index.to_series().isin(surv.keys()), lambda x: "on surveillance: " + d.at[x, "surveillance"])
    fail(liq.isna() | (liq < g["min_median_value_60d_cr"]),
         lambda s: f"liquidity {liq[s]:.1f} cr < {g['min_median_value_60d_cr']}" if pd.notna(liq[s]) else "no liquidity data")
    if g.get("require_positive_eps", True):
        fail(~(d["eps_used"] > 0), lambda s: "TTM EPS <= 0" if pd.notna(d.at[s, "eps_used"]) else "no EPS")
    fail(num(d, "pledge_pct_of_promoter") > g["max_promoter_pledge_pct"], "promoter pledge > 50%")
    fail(~(num(d, "quarters_available") >= g["min_quarters"]), lambda s: f"fewer than {g['min_quarters']} quarters")
    if g.get("momentum_avoid") and "mom_avoid" in d:
        fail(d["mom_avoid"].astype(bool), lambda s: "momentum avoid: " + str(d.at[s, "mom_avoid_reason"]))
    d["gate_fail_reasons"] = reasons.map("; ".join)
    pool = d["gate_fail_reasons"] == ""
    d["passed_gates"] = pool
    sec, nc = d["sector"], cfg["normalise"]
    p = lambda x, lower=False: P(x, sec, pool, nc, lower)

    # ---- 3.3 pillars
    vc = cfg["valuation"]
    peer_med = d["pe_used"].where(pool).groupby(sec).transform("median")
    peer_n = d["pe_used"].where(pool).groupby(sec).transform("count")
    peer_ok = (peer_n >= nc["min_sector_size"]) & ~sec.isin(nc["universe_sectors"])
    d["peer_pe_median"] = peer_med.where(peer_ok)
    d["roe_pb"] = (num(d, "roe_ttm") / d["pb_v"]).where(fin)
    vparts = {"pe_hist": p(num(d, "hm_pe_percentile_hist"), lower=True),
              "pe_vs_peer": p(np.log(d["peer_pe_median"] / d["pe_used"])),
              "peg": p(d["peg_v"], lower=True).fillna(vc["peg_neutral"]).where(pool),
              "ev_ebitda": p(d["ev_ebitda_v"], lower=True),
              "roe_pb": p(d["roe_pb"])}
    hi_debt = d["de_v"] > vc["high_debt_de"]
    V = blend(vparts, vc["nonfinancial"]).where(~hi_debt, blend(vparts, vc["high_debt"])).where(~fin, blend(vparts, vc["financial"]))

    qparts = {"roe_3y": p(d["roe_3y"]), "roce_3y": p(d["roce_3y"]), "margin_slope_8q": p(d["margin_slope_8q"].where(~fin)),
              "de": p(d["de_v"], lower=True), "de_change": p(d["de_change"].where(~fin), lower=True),
              "cfo_pat_3y": p(d["cfo_pat_3y"].where(~fin)), "roa": p(d["roa"].where(fin)),
              "promoter_change": p(d["promoter_chg_v"]), "pledge": p(d["pledge_v"], lower=True)}
    qn = {k: 1.0 for k in cfg["quality"]["nonfinancial"]}
    qf = {k: 1.0 for k in cfg["quality"]["financial"]}
    Q = blend(qparts, qn).where(~fin, blend(qparts, qf))

    gparts = {"rev_cagr_3y": p(num(d, "rev_cagr_3y")), "pat_cagr_3y": p(d["pat_cagr_3y"]),
              "pat_yoy_median_8q": p(d["pat_yoy_median_8q"]), "consistency_8q": p(d["consistency_8q"])}
    G = blend(gparts, cfg["growth"])
    T = p(num(d, "t_technical_score"))
    d["news_raw"], n_news = news_raw(day, cfg, d.index)
    N = p(d["news_raw"])

    # ---- 3.10 X: macro fit (per stock) from the regime signal, world indices and FII/DII holding changes
    reg = load_regime(day, cfg)
    regime = (reg or {}).get("effective_label") or "neutral"
    sig = float((reg or {}).get("signal") or 0.0)
    mc = cfg.get("macro_fit") or {}
    xparts = {}
    if mc:
        beta_pct = P(num(d, "hm_beta_1y"), sec, pool, {**nc, "min_sector_size": 10 ** 9})   # across all, not by sector
        xparts["beta_fit"] = 50 + sig * (beta_pct - 50)
        xparts["global_link"] = global_link(sec, load_global(day), reg, mc).where(pool)
        fii20 = (reg or {}).get("fii_20d_net_cr")
        ic = mc["inst_flow"]
        a_fii = 0.5 if fii20 is None else ic["fii_weight_when_fii_buying" if fii20 > 0 else "fii_weight_when_fii_selling"]
        xparts["inst_flow"] = blend({"fii": p(num(d, "fii_chg_q")), "dii": p(num(d, "dii_chg_q"))},
                                    {"fii": a_fii, "dii": 1 - a_fii})
        X = blend(xparts, mc["parts"])
    else:
        X = pd.Series(np.nan, index=d.index)

    # P: price momentum, percentile across ALL liquid NSE stocks (not by sector: that is how it was tested)
    Pm = num(d, "mom_pct") * 100

    miss = cfg["missing_pillar_score"]
    notes = pd.Series("", index=d.index)
    for name, s in (("Q", Q), ("V", V), ("G", G), ("T", T), ("N", N), ("X", X), ("P", Pm)):
        notes = notes + np.where(pool & s.isna(), f"{name}=neutral(no data); ", "")
    Q, V, G, T, N, X, Pm = (s.where(~pool | s.notna(), miss) for s in (Q, V, G, T, N, X, Pm))
    vt = cfg["value_trap"]
    capped = (Q < vt["q_below"]) & (V > vt["v_cap"])
    notes = notes + np.where(capped, "value-trap guard: V capped; ", "")
    V = V.where(~capped, vt["v_cap"])
    rw = ((cfg.get("regime") or {}).get("weights") or {}).get(regime) if reg else None
    w = rw or cfg["weights"]
    S_raw = (w["Q"] * Q + w["V"] * V + w["G"] * G + w["T"] * T + w["N"] * N + w.get("X", 0) * X + w.get("P", 0) * Pm) \
        / sum(w.get(k, 0) for k in ("Q", "V", "G", "T", "N", "X", "P"))

    # ---- 3.5 confidence
    cc = cfg["confidence"]
    pe_a, pe_b = d["pe_used"], num(d, "pe_api").where(lambda x: x > 0)
    c_src = (1 - (pe_a - pe_b).abs() / ((pe_a + pe_b) / 2)).clip(lower=cc["src_floor"]).fillna(1.0)
    years = num(d, "hm_pe_hist_days") / 252
    c_hist = (cc["hist_base"] + cc["hist_per_year"] * years).clip(upper=1).fillna(cc["hist_base"])
    c_oneoff = np.where(rank_stocks.truthy(d["one_off_flag"]) if "one_off_flag" in d else False, cc["oneoff"], 1.0)
    c_ipo = np.where(num(d, "listing_age_years") < cc["ipo_years"], cc["ipo"], 1.0)
    age_days = (pd.Timestamp(day) - pd.to_datetime(d["latest_quarter_end"], errors="coerce")).dt.days
    c_fresh = np.where(age_days > cc["fresh_days"], cc["fresh"], 1.0)
    C = (c_src * c_hist * c_oneoff * c_ipo * c_fresh).clip(lower=cc["floor"])

    # ---- 3.6 risk penalty
    rk = cfg["risk"]
    shares = num(d, "market_cap_cr") * 1e7 / num(d, "close")
    sell_pct, deal_days = net_selling_pct(day, rk["large_selling"]["days"], shares)
    d["net_sell_pct_30d"] = sell_pct.reindex(d.index)
    vol_cut = num(d, "hm_vol_60d_pct").where(pool).quantile(1 - rk["high_vol"]["top_pct"] / 100)
    pledge = num(d, "pledge_pct_of_promoter")
    dtr = num(d, "days_to_results")
    rules = {
        "falling": ((num(d, "t_dist_sma200_pct") < 0) & (num(d, "t_ret_3m_pct") < rk["falling"]["ret_3m_below"]), rk["falling"]["points"]),
        "pledge_20_50": ((pledge > rk["pledge"]["from"]) & (pledge <= rk["pledge"]["to"]), rk["pledge"]["points"]),
        "large_selling": (d["net_sell_pct_30d"] >= rk["large_selling"]["min_net_sell_pct_of_shares"], rk["large_selling"]["points"]),
        "results_soon": ((dtr >= 0) & (dtr <= rk["results_soon"]["days"]), rk["results_soon"]["points"]),
        "high_vol_60d": (num(d, "hm_vol_60d_pct") >= vol_cut, rk["high_vol"]["points"]),
    }
    hb = rk.get("high_beta")
    if hb:
        rules["high_beta_" + regime] = ((num(d, "hm_beta_1y") >= hb["min_beta"]) & (regime in hb["regimes"]),
                                        hb["points"])
    R = sum(m.fillna(False).astype(float) * pts for m, pts in rules.values()).clip(upper=rk["cap"])
    d["risk_reasons"] = [";".join(k for k, (m, _) in rules.items() if bool(m.fillna(False)[s])) for s in d.index]

    S_final = C * S_raw + (1 - C) * 50 - R
    for k, v in {"Q": Q, "V": V, "G": G, "T": T, "N": N, "X": X, "P": Pm, "S_raw": S_raw, "C": C, "R": R, "S_final": S_final,
                 "c_src": c_src, "c_hist": c_hist, "c_oneoff": c_oneoff, "c_ipo": c_ipo, "c_fresh": c_fresh}.items():
        d[k] = pd.Series(v, index=d.index).where(pool)
    d["pillar_notes"] = notes.where(pool, "")
    for name, parts in (("v", vparts), ("q", qparts), ("g", gparts), ("x", xparts)):
        for k, s in parts.items():
            d[f"{name}_{k}"] = s
    d["liquidity_cr"], d["liquidity_basis"] = liq, liq_src
    d["regime"] = regime
    d["M"] = (reg or {}).get("M")

    order = d[pool].sort_values(["S_final", "Q", "symbol"], ascending=[False, False, True]).index
    d["model_rank"] = pd.Series(range(1, len(order) + 1), index=order).reindex(d.index)
    gaps = data_gaps(d, pool, surv, surv_src, n_news, deal_days, tech, hist, aud, day, reg, w)
    return d, gaps, {"regime": regime, "M": d["M"].iloc[0] if len(d) else None, "weights": w,
                     "reason": (reg or {}).get("effective_reason", "no regime file -> default weights")}


def data_gaps(d, pool, surv, surv_src, n_news, deal_days, tech, hist, aud, day, reg=None, w=None):
    n = int(pool.sum())
    cov = lambda c: int(d.loc[pool, c].notna().sum()) if c in d else 0
    rows = [
        ("ASM/GSM surveillance lists", "NOT CHECKED" if surv is None else ("ok" if surv_src.startswith(day) else "STALE"),
         f"{len(surv)} symbols from {surv_src}" if surv else "no file",
         "nse_scraper.py page 'surveillance' -> market_data/<date>/surveillance/ (current lists: fetch daily)"),
        ("Bank GNPA / NNPA / NIM", "MISSING", "0", "not in Tapetide data; banks use ROE 3y, ROCE 3y, ROA, promoter, pledge"),
        ("Sector (peer_group)", "PARTIAL", f"{int((d.loc[pool, 'sector'] != 'Unclassified').sum())}/{n} classified",
         "sector = Industry from reference/ind_*.csv index lists; stocks in no list are ranked against all stocks "
         "(add reference/peer_overrides.csv to label them)"),
        ("Technical score", "ok" if tech is not None else "MISSING", f"{cov('t_technical_score')}/{n}", "technical_ranking.csv"),
        ("Own-history P/E", "ok" if hist is not None else "MISSING", f"{cov('hm_pe_percentile_hist')}/{n}", "history_metrics.csv"),
        ("60-day liquidity / volatility", "ok" if hist is not None else "FALLBACK", f"{cov('hm_turnover_med_60d_cr')}/{n}",
         "history_metrics.csv (fallback: 20-day average from merge_bhavcopy)"),
        ("Second P/E source (c_src)", "ok" if aud is not None else "MISSING", f"{cov('pe_api')}/{n}", "Tapetide quote P/E"),
        ("3-year statements (ROCE, CFO/PAT, PAT CAGR)", "ok", f"{cov('roce_3y')}/{cov('cfo_pat_3y')}/{cov('pat_cagr_3y')} of {n}", "Tapetide cache"),
        ("8-quarter metrics (margin slope, YoY median)", "ok", f"{cov('margin_slope_8q')}/{cov('pat_yoy_median_8q')} of {n}", "Tapetide quarterly"),
        ("News (sentiment, date)", "ok" if n_news else "MISSING", f"{n_news} stocks with articles",
         "materiality is not in the data: taken from tags (selection.yaml news.materiality)"),
        ("Bulk/block deals (30 days)", "PARTIAL" if deal_days < 15 else "ok", f"{deal_days} dated folders",
         "no promoter flag in the data: rule = net selling >= 0.25% of shares"),
    ]
    if reg is None:
        rows.append(("Market regime (M)", "MISSING", "0", "no market_regime_today.json (macro_regime.py): neutral "
                     "weights, X uses beta_fit = 50 and no global link"))
    else:
        subs = reg.get("sub_scores") or {}
        fl = (reg.get("details") or {}).get("flows") or {}
        rows += [
            ("Market regime (M)", "ok" if not reg.get("gaps") else "PARTIAL", f"M {reg.get('M')}",
             f"effective {reg.get('effective_label')} ({reg.get('effective_reason')}); weights {w}"),
            ("FII/DII cash flows", "ok" if subs.get("flows") is not None else "MISSING",
             f"{fl.get('sessions', 0)} sessions of history", fl.get("note") or fl.get("method", "")),
            ("World indices", "ok" if subs.get("global") is not None else "MISSING", f"global {subs.get('global')}",
             "global_indices.py (moneycontrol feed)"),
            ("Breadth", "ok" if subs.get("breadth") is not None else "MISSING", f"breadth {subs.get('breadth')}",
             "history_metrics.py market_regime.csv"),
        ]
    rows.append(("Macro fit inputs (beta, FII/DII holding change)", "ok",
                 f"beta {cov('hm_beta_1y')}/{n}, fii_chg_q {cov('fii_chg_q')}/{n}", "history_metrics + Tapetide shareholding"))
    return pd.DataFrame(rows, columns=["input", "status", "coverage", "note"])


# =============================================================== 5. selection (3.8)
def select(d, cfg, prev):
    sc = cfg["selection"]
    ranked = d[d["passed_gates"]].sort_values("model_rank")
    chosen, sectors = [], {}
    def ok(s):
        sec = d.at[s, "sector"]
        return sec in sc["uncapped_sectors"] or sectors.get(sec, 0) < sc["max_per_sector"]
    def take(s, rule):
        chosen.append((s, rule))
        sectors[d.at[s, "sector"]] = sectors.get(d.at[s, "sector"], 0) + 1
    top = cfg["top_n"]
    for s in ranked.index:                                              # 1. incumbents that held on
        if s in prev and d.at[s, "model_rank"] <= sc["buffer_keep_rank"] and ok(s) and len(chosen) < top:
            take(s, "incumbent")
    for s in ranked.index:                                              # 2. new entries from the top ranks
        if s not in prev and d.at[s, "model_rank"] <= sc["buffer_entry_rank"] and ok(s) and len(chosen) < top:
            take(s, "new")
    if sc.get("fill_beyond_buffer", True):                              # 3. fill what is left, in rank order
        picked = {c for c, _ in chosen}
        for s in ranked.index:
            if s not in picked and ok(s) and len(chosen) < top:
                take(s, "fill")
    chosen.sort(key=lambda x: d.at[x[0], "model_rank"])
    return chosen


def thesis(r):
    rr = f" - R {r['R']:.0f} ({r['risk_reasons']})" if r["R"] else ""
    return (f"Equation: S_final {r['S_final']:.1f} = C {r['C']:.2f} x S_raw {r['S_raw']:.1f} + (1-C) x 50{rr}. "
            f"Q {r['Q']:.0f}, V {r['V']:.0f}, G {r['G']:.0f}, T {r['T']:.0f}, N {r['N']:.0f}, X {r['X']:.0f} "
            f"(regime {r['regime']}); P/E {r['pe_used']:.1f}"
            + (f" vs sector median {r['peer_pe_median']:.1f}" if pd.notna(r["peer_pe_median"]) else ""))


def select_fresh(d, cfg, top_syms, day):
    """Fresh list (3.11): biggest S_final risers outside the Top 15, with a cooldown so it does not repeat either."""
    fc = cfg.get("fresh") or {}
    cols = ["slot", "symbol", "sector", "model_rank", "S_final", "dS_1d", "dS_5d", "rank_change_5d", "T", "N", "X",
            "reason"]
    if not fc:
        return pd.DataFrame(columns=cols)
    hist = score_history(day, int(fc["lookback_sessions"]))
    cool = previous_fresh(day, int(fc["cooldown_sessions"]))
    c = d[d["passed_gates"] & ~d.index.isin(top_syms) & (d["model_rank"] <= fc["max_rank"]) & ~d.index.isin(cool)].copy().rename_axis(None)
    S = lambda h, col: pd.to_numeric(h[col], errors="coerce").reindex(c.index) if col in h else pd.Series(np.nan, c.index)
    if len(hist) >= 2:
        d1, dn = hist[0][1], hist[-1][1]
        c["dS_1d"] = c["S_final"] - S(d1, "S_final")
        c["dS_5d"] = c["S_final"] - S(dn, "S_final")
        c["dT"] = c["T"] - S(dn, "T")
        old_rank = S(dn, "model_rank")
        c["rank_change_5d"] = old_rank - c["model_rank"]            # positive = moved up
        c = c[c["dS_5d"] > 0].sort_values(["dS_5d", "dT", "N", "symbol"], ascending=[False, False, False, True])
        span = f"{len(hist)} sessions"
        def why(s):
            o, r = old_rank.get(s), c.at[s, "model_rank"]
            head = (f"new in top {fc['max_rank']} (was {'unranked' if pd.isna(o) else f'rank {o:.0f}'})"
                    if pd.isna(o) or o > fc["max_rank"] else f"rank {o:.0f}->{r:.0f} in {span}")
            dt = c.at[s, "dT"]
            return f"{head}; S {c.at[s, 'dS_5d']:+.1f}" + (f", T {dt:+.0f}" if pd.notna(dt) else "")
        c["reason"] = [why(s) for s in c.index]
    else:
        c["dS_1d"] = c["dS_5d"] = c["rank_change_5d"] = np.nan
        c["_tn"] = c["T"] + c["N"]
        c = c.sort_values(["_tn", "model_rank", "symbol"], ascending=[False, True, True])
        c["reason"] = "no history yet: best T + N outside the Top 15"
    chosen, sectors = [], {}
    for s in c.index:
        sec = d.at[s, "sector"]
        if sectors.get(sec, 0) >= fc["max_per_sector"]:
            continue
        chosen.append(s)
        sectors[sec] = sectors.get(sec, 0) + 1
        if len(chosen) >= fc["n"]:
            break
    out = c.loc[chosen].copy()
    out.insert(0, "slot", range(1, len(out) + 1))
    return out[[k for k in cols if k in out.columns]]


OUT = ["model_rank", "symbol", "name", "sector", "is_fin", "passed_gates", "gate_fail_reasons", "S_final", "S_raw", "mom_rank", "mom_avoid_reason",
       "Q", "V", "G", "T", "N", "X", "P", "C", "R", "regime", "M", "risk_reasons", "pillar_notes", "c_src", "c_hist", "c_oneoff", "c_ipo",
       "c_fresh", "close", "pe_used", "pe_api", "peer_pe_median", "peg_v", "ev_ebitda_v", "pb_v", "roe_pb",
       "hm_pe_percentile_hist", "hm_pe_hist_days", "roe_3y", "roce_3y", "roa", "margin_slope_8q", "de_v", "de_change",
       "cfo_pat_3y", "promoter_chg_v", "pledge_pct_of_promoter", "surveillance", "band_cuts_recent", "rev_cagr_3y", "pat_cagr_3y", "pat_yoy_median_8q",
       "consistency_8q", "t_technical_score", "t_dist_sma200_pct", "t_ret_3m_pct", "news_raw", "net_sell_pct_30d",
       "hm_vol_60d_pct", "hm_beta_1y", "fii_chg_q", "dii_chg_q", "liquidity_cr", "liquidity_basis", "days_to_results", "latest_quarter_end", "listing_age_years",
       "one_off_flag"]


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Stage 1 scoring equation -> Top 15")
    ap.add_argument("--date", required=True)
    ap.add_argument("--config", default="selection.yaml")
    ap.add_argument("--ranking-config", default="ranking_config.yaml", help="for the shared P/E / PEG basis")
    ap.add_argument("--explain", metavar="SYMBOL")
    a = ap.parse_args()
    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    rcfg = yaml.safe_load(open(a.ranking_config, encoding="utf-8"))
    date.fromisoformat(a.date)

    d, gaps, reg = score(a.date, cfg, rcfg)
    prev, prev_day = previous_top(a.date)
    chosen = select(d, cfg, set(prev))
    D = ROOT / a.date

    out = d[[c for c in OUT if c in d.columns] + sorted(c for c in d.columns if re.match(r"^[vqgx]_", c))].copy()
    out = out.sort_values(["model_rank", "symbol"], na_position="last")
    num_cols = out.select_dtypes("number").columns
    out[num_cols] = out[num_cols].round(3)
    out.to_csv(D / "stage1_scores.csv", index=False)

    sel_cols = ["symbol", "sector", "model_rank", "S_final", "Q", "V", "G", "T", "N", "X", "P", "C", "R", "regime", "M"]
    top = d.loc[[s for s, _ in chosen], sel_cols].copy()
    top.insert(0, "slot", range(1, len(top) + 1))
    top.insert(3, "source", "EQUATION")
    top["entry_rule"] = [r for _, r in chosen]
    top["thesis"] = [thesis(d.loc[s]) for s, _ in chosen]
    top["passed_gates"] = True
    top["days_to_results"] = num(d, "days_to_results").reindex(top.index)
    streak = top15_streak(a.date, top.index)
    top["days_in_top15"] = [streak[s] for s in top.index]
    top.round(2).to_csv(D / "stage1_top15.csv", index=False)
    fresh = select_fresh(d, cfg, set(top.index), a.date)
    fresh.round(2).to_csv(D / "stage1_fresh.csv", index=False)
    pool = d[d["passed_gates"] & ~d.index.isin(top.index)].sort_values("model_rank")
    pool = pool[sel_cols].assign(passed_gates=True, days_to_results=num(d, "days_to_results").reindex(pool.index),
                                 thesis=[thesis(d.loc[s]) for s in pool.index])
    pool.round(2).to_csv(D / "stage1_pool.csv", index=False)
    gaps.to_csv(D / "stage1_data_gaps.csv", index=False)
    log.info("Regime %s (M %s; %s) -> weights %s", reg["regime"], reg["M"], reg["reason"], reg["weights"])

    n_pass = int(d["passed_gates"].sum())
    fails = d.loc[~d["passed_gates"], "gate_fail_reasons"].str.split("; ").explode().str.replace(r"[\d.]+ cr.*", "cr", regex=True)
    log.info("%d stocks | %d passed the gates | failed: %s", len(d), n_pass,
             "; ".join(f"{k} {v}" for k, v in fails.str.replace(r":.*", "", regex=True).value_counts().items()))
    log.info("Top %d selected (%s) | previous Top 15: %s | pool for Stage 2: %d stocks (ranks %d-%d)",
             len(top), ", ".join(f"{r} {n}" for r, n in pd.Series([r for _, r in chosen]).value_counts().items()),
             prev_day or "none (first run: plain rank order)", len(pool),
             int(pool["model_rank"].min()) if len(pool) else 0, int(pool["model_rank"].max()) if len(pool) else 0)
    for _, g in gaps[gaps["status"] != "ok"].iterrows():
        log.warning("data gap: %s -> %s (%s). %s", g["input"], g["status"], g["coverage"], g["note"])
    log.info("Saved %s, %s, %s, %s, %s", D / "stage1_scores.csv", D / "stage1_top15.csv", D / "stage1_fresh.csv",
             D / "stage1_pool.csv", D / "stage1_data_gaps.csv")
    pd.set_option("display.width", 250)
    print("\n" + top[["slot", "symbol", "sector", "model_rank", "S_final", "Q", "V", "G", "T", "N", "X", "P", "C", "R",
                      "entry_rule", "days_in_top15"]].round(1).to_string(index=False))
    print("\nFresh (outside the Top 15):\n" + (fresh.round(1).to_string(index=False) if len(fresh) else "none"))
    if a.explain:
        s = a.explain.upper()
        print(f"\n{s}:\n" + (out.set_index("symbol").loc[s].to_string() if s in out["symbol"].values else "not found"))


if __name__ == "__main__":
    main()
