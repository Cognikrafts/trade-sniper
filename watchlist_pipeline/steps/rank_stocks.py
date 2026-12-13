"""
Rank the watchlist on valuation, quality and growth, following the rules in your Watchlist Data Guide.

Usage (run from the folder that contains market_data/):
    python rank_stocks.py                                # latest folder with fundamentals_enriched.csv
    python rank_stocks.py --date 2026-11-27 --top 30
    python rank_stocks.py --explain TRENT                # why does this stock rank where it does?
    python rank_stocks.py --sector "Capital Goods"       # show one peer group
    python rank_stocks.py --include-loss-makers          # rank loss-making stocks too (default: excluded)
    python rank_stocks.py --peer-weight 0.7 --min-peers 4

All weights and thresholds live in ranking_config.yaml.

Input   market_data/<date>/fundamentals_enriched.csv   (from merge_reference.py)
Output  market_data/<date>/fundamental_ranking.csv              one row per stock: rank, scores, confidence, key metrics, red flags
        market_data/<date>/fundamental_ranking_components.csv   every component score + confidence penalties (the "why")

Method
  * Every metric is turned into a percentile score (0-100, higher = better) among rank-eligible stocks of the
    same type (banks/financials are compared only with each other). Where a peer group has enough members the
    score blends the percentile within the peer group and within the whole universe.
  * valuation_score = weighted average of P/E (one-off adjusted), EV/EBITDA, PEG, P/B, P/E discount vs peers,
                        + forward P/E and analyst-target upside (extras).
    quality_score   = ROE, ROCE, margin trend, debt, interest cover, cash conversion, promoter holding, promoter pledge,
                        + Piotroski and Altman Z (extras).
    growth_score    = recent quarterly PAT growth and its consistency, revenue growth, 3-year CAGRs,
                        + analyst EPS/revenue growth estimates, last earnings surprise, beat streak (extras).
  * "extras" come from fundamentals_fetch.py (Tapetide forecasts + screener ratios), usually for the top-N stocks only.
    They are OPTIONAL components (config optional_components): scored where present, never counted as missing data.
  * confidence (0-100) starts at 100 and loses points for recent IPOs, imminent results, stale fundamentals,
    price jumps, missing data, thin liquidity ... composite = base x (1 - w + w x confidence/100).
  * Loss-makers are excluded from the value ranking; banks use P/B + ROE; a one-off gain is removed from EPS.
"""
import argparse
import copy
import logging
import re
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

ROOT = Path("market_data")
log = logging.getLogger("rank")

VAL = {"pe": False, "ev_ebitda": False, "peg": False, "pb": False, "peer_discount": True,
       "fwd_pe": False, "target_upside": True}                                       # name -> higher is better
QUAL = {"roe_3y": True, "roe_ttm": True, "roce_ttm": True, "opm_trend": True, "de_ratio": False,
        "interest_coverage": True, "cfo_to_pat": True, "promoter_pct": True, "promoter_chg_q": True,
        "promoter_pledge": False, "piotroski": True, "altman_z": True}
GRO = {"pat_growth": True, "growth_consistency": True, "rev_yoy_q0": True, "eps_cagr_3y": True, "rev_cagr_3y": True,
       "est_eps_growth": True, "est_rev_growth": True, "eps_surprise": True, "beat_streak": True}


# =============================================================== helpers
def num(df, c):
    return pd.to_numeric(df[c], errors="coerce") if c in df.columns else pd.Series(np.nan, index=df.index)


def truthy(s):
    return s.map(lambda v: str(v).strip().lower() in ("true", "1", "y", "yes"))


def goodness(s, higher):
    """Percentile score 0-100 (higher = better). NaN stays NaN."""
    n = s.notna().sum()
    if n == 0:
        return s
    r = s.rank(method="average")
    return r / n * 100 if higher else (n - r + 1) / n * 100


def latest_date():
    ds = sorted(d.name for d in ROOT.iterdir()
                if d.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", d.name) and (d / "fundamentals_enriched.csv").exists())
    return ds[-1] if ds else None


# =============================================================== 1. derived metrics
def prepare(df, cfg):
    d = df.copy()
    d["symbol"] = d["symbol"].astype(str).str.strip().str.upper()
    d["is_fin"] = truthy(d["is_financial"]) if "is_financial" in d.columns else False
    d["eligible"] = truthy(d["rank_eligible"]) if "rank_eligible" in d.columns else True
    d["peer_group"] = d["peer_group"] if "peer_group" in d.columns else "Unclassified"
    d["flags"] = d["flags"].fillna("").astype(str) if "flags" in d.columns else ""

    close, eps, pat = num(d, "close"), num(d, "eps_ttm"), num(d, "pat_ttm_cr")
    exc = num(d, "implied_exceptional_ttm")
    one_off = truthy(d["one_off_flag"]) if "one_off_flag" in d.columns else pd.Series(False, index=d.index)
    # remove a one-off (pre-tax, so scale by 1 - tax) from EPS when the data flags one
    adj_pat = pat - exc * (1 - cfg["tax_rate"])
    use_adj = one_off & (pat > 0) & exc.notna() & (adj_pat > 0)
    eps_used = eps.where(~use_adj, eps * adj_pat / pat)
    d["one_off_adjusted"] = np.where(use_adj, "Y", "N")
    d["eps_used"] = eps_used
    d["pe_used"] = (close / eps_used).where(eps_used > 0)

    d["pb_v"] = num(d, "pb").where(num(d, "pb") > 0)
    d["ev_ebitda_v"] = num(d, "ev_ebitda").where(~d["is_fin"] & (num(d, "ev_ebitda") > 0))
    cagr = num(d, "eps_cagr_3y")
    d["peg_v"] = (d["pe_used"] / cagr).where((cagr > 0) & d["pe_used"].notna()).clip(upper=cfg["peg_max"])
    de = num(d, "de_ratio")
    d["de_v"] = de.where(~d["is_fin"] & (de >= 0))

    d["opm_trend"] = num(d, "opm_latest") - num(d, "opm_4q_ago")
    q = pd.concat([num(d, f"pat_yoy_q{i}") for i in range(4)], axis=1).clip(-100, 300)
    n_q = q.notna().sum(axis=1)
    d["pat_growth"] = q.median(axis=1).where(n_q >= 2)
    d["growth_consistency"] = ((q > 0).sum(axis=1) / n_q).where(n_q >= 2)
    d["cfo_v"] = num(d, "cfo_to_pat").clip(-1, 1.5)
    d["icr_v"] = num(d, "interest_coverage").clip(upper=50).where(~d["is_fin"])
    d["roce_v"] = num(d, "roce_ttm").where(~d["is_fin"])
    prom = num(d, "promoter_pct")
    d["promoter_v"] = prom.where(prom > 0)                    # 0% = widely held (e.g. ICICI Bank), not a weakness
    d["promoter_chg_v"] = num(d, "promoter_chg_q").where(prom > 0)
    # promoter pledge (NSE pledged data, from merge_reference.py): % of promoter shares encumbered, LOWER is better.
    # Blank = no pledge filing matched (not scored, no penalty); 0 = a filing that reports nothing pledged.
    d["pledge_v"] = num(d, "pledge_pct_of_promoter").where(prom > 0)

    # ---- Tapetide extras (fundamentals_fetch.py): analyst forecasts + screener ratios. All optional: a stock
    # without them is simply scored on the remaining components.
    x = cfg.get("extras", {})
    d["fwd_pe_v"] = num(d, "fc_fwd_pe").where(num(d, "fc_fwd_pe") > 0).clip(upper=x.get("fwd_pe_max", 200))
    d["target_upside_v"] = num(d, "fc_target_upside_pct").clip(*x.get("upside_clip", (-50, 100)))
    d["est_eps_growth"] = num(d, "fc_eps_growth_est_pct").clip(*x.get("growth_clip", (-50, 100)))
    d["est_rev_growth"] = num(d, "fc_rev_growth_est_pct").clip(*x.get("growth_clip", (-50, 100)))
    d["eps_surprise"] = num(d, "fc_last_eps_surprise_pct").clip(*x.get("surprise_clip", (-50, 50)))
    d["beat_streak"] = num(d, "fc_surprise_beats_4")
    d["piotroski_v"] = num(d, "sr_piotroski")
    d["altman_v"] = num(d, "sr_altman_z").clip(upper=x.get("altman_max", 10)).where(~d["is_fin"])
    return d


def add_peer_median(d, pool, cfg):
    """Peer median P/E per (peer group, banks-or-not); only groups with enough valid members."""
    ok = pool & d["pe_used"].notna() & d["peer_group"].notna() & (d["peer_group"] != "Unclassified")
    g = d[ok].groupby(["peer_group", "is_fin"])["pe_used"]
    med = g.median().where(g.count() >= cfg["peers"]["min_peers"]).dropna()
    key = list(zip(d["peer_group"], d["is_fin"]))
    d["peer_pe_median"] = [med.get(k, np.nan) for k in key]
    d["peer_discount"] = 1 - d["pe_used"] / d["peer_pe_median"]
    d["peer_discount_pct"] = d["peer_discount"] * 100


# =============================================================== 2. percentile scores
def component_scores(d, comps, pool, cfg):
    """comps: {score name: (source column, higher_is_better)}."""
    w, min_peers = cfg["peers"]["peer_weight"], cfg["peers"]["min_peers"]
    peer_ok = d["peer_group"].notna() & (d["peer_group"] != "Unclassified")
    out = pd.DataFrame(np.nan, index=d.index, columns=list(comps))
    for seg in (False, True):
        segmask = pool & (d["is_fin"] == seg)
        for name, (col, higher) in comps.items():
            x = d[col].where(segmask)
            if x.notna().sum() == 0:
                continue
            uni = goodness(x, higher)
            peer = pd.Series(np.nan, index=d.index)
            xi = x[peer_ok & x.notna()]
            if len(xi):
                grp = d.loc[xi.index, "peer_group"]
                peer.loc[xi.index] = xi.groupby(grp).transform(
                    lambda s: goodness(s, higher) if s.notna().sum() >= min_peers else np.nan)
            blended = (w * peer + (1 - w) * uni).where(peer.notna(), uni)
            out.loc[x.notna(), name] = blended[x.notna()]
    return out


def weighted(comp, weights, is_fin, w_fin, min_cov, optional=()):
    """Weighted average over available components, separate weights for banks. Returns (score, coverage).
    `optional` components (Tapetide extras, only fetched for the top-N stocks) add to the score where they exist
    but are left out of the coverage denominator, so a stock without them is not penalised."""
    score, cov = pd.Series(np.nan, index=comp.index), pd.Series(np.nan, index=comp.index)
    for seg, wts in ((False, weights), (True, w_fin)):
        rows = is_fin == seg
        cols = [c for c in wts if c in comp.columns and wts[c] and comp[c].notna().any()]
        if not cols or not rows.any():
            continue
        w = pd.Series({c: wts[c] for c in cols})
        sub = comp.loc[rows, cols]
        wsum = (sub.notna() * w).sum(axis=1)
        s = (sub.fillna(0) * w).sum(axis=1) / wsum.replace(0, np.nan)
        req = w[[c for c in cols if c not in optional]]
        c = (sub[req.index].notna() * req).sum(axis=1) / req.sum() if len(req) else wsum / w.sum()
        score.loc[rows], cov.loc[rows] = s.where(c >= min_cov), c
    return score, cov


# =============================================================== 3. confidence + red flags
def confidence(d, cov, cfg):
    cc = cfg["confidence"]
    tokens = d["flags"].map(lambda s: {t for t in str(s).split(";") if t and t != "nan"})
    pen = pd.DataFrame(0.0, index=d.index, columns=[])
    for tok, pts in cc["flag_penalties"].items():
        pen[tok] = tokens.map(lambda s, t=tok: pts if t in s else 0.0)
    pen["unclassified_peer_group"] = np.where(d["peer_group"].fillna("Unclassified") == "Unclassified", cc["unclassified_peer_group"], 0.0)
    pen["no_peer_median"] = np.where(d["peer_pe_median"].isna() & ~d["is_fin"], cc["no_peer_median"], 0.0)
    pen["bank_metrics_missing"] = np.where(d["is_fin"], cc["financial_without_bank_metrics"], 0.0)
    nq = num(d, "quarters_available")
    pen["few_quarters"] = np.where(nq < cc["few_quarters"]["below"], cc["few_quarters"]["penalty"], 0.0)
    pen["few_quarters"] = np.where(nq < cc["very_few_quarters"]["below"], cc["very_few_quarters"]["penalty"], pen["few_quarters"])
    liq = num(d, "avg_traded_value_20d_cr").fillna(num(d, "traded_value_cr"))
    pen["thin_liquidity"] = np.where(liq < cc["thin_liquidity"]["below_cr"], cc["thin_liquidity"]["penalty"], 0.0)
    for k, pts in cc["coverage_penalty"].items():
        pen[f"missing_{k}_data"] = ((1 - cov[k].fillna(0)) * pts).round(1)
    conf = (100 - pen.sum(axis=1)).clip(0, 100)
    notes = pen.apply(lambda r: "; ".join(f"{k}:-{v:g}" for k, v in r.items() if v), axis=1)
    return conf, notes


def red_flags(d, cfg):
    r = cfg["red_flags"]
    nf = ~d["is_fin"]
    rules = {
        "weak_roe_3y": num(d, "roe_3y") < r["roe_3y_below"],
        "weak_roce": nf & (num(d, "roce_ttm") < r["roce_below"]),
        "high_debt": nf & (num(d, "de_ratio") > r["de_above"]),
        "debt_rising": nf & (num(d, "debt_latest") > num(d, "debt_1y_ago") * (1 + r["debt_rise_pct"] / 100)) & (num(d, "de_ratio") > 0.5),
        "low_interest_cover": nf & (num(d, "interest_coverage") < r["interest_coverage_below"]),
        "poor_cash_conversion": num(d, "cfo_to_pat") < r["cfo_to_pat_below"],
        "margin_falling": d["opm_trend"] <= -r["margin_drop_pts"],
        "profit_falling": pd.concat([num(d, f"pat_yoy_q{i}") < 0 for i in range(4)], axis=1).sum(axis=1) >= r["pat_down_quarters"],
        "promoter_selling": num(d, "promoter_chg_q") <= -r["promoter_drop_pts"],
        "high_pledge": num(d, "pledge_pct_of_promoter") >= r["pledge_above_pct"],
        "stretched_peg": d["peg_v"] > r["peg_above"],
        "expensive_vs_peers": d["peer_discount_pct"] <= r["expensive_vs_peers_pct"],
        # Tapetide extras (rules stay False when the data is absent)
        "analyst_downside": num(d, "fc_target_upside_pct") <= r.get("target_downside_pct", -10),
        "earnings_miss": num(d, "fc_last_eps_surprise_pct") <= r.get("eps_miss_pct", -10),
        "weak_piotroski": num(d, "sr_piotroski") <= r.get("piotroski_at_most", 3),
        "distress_zone": nf & (num(d, "sr_altman_z") < r.get("altman_below", 1.8)),
        "negative_news": num(d, "ev_negative_30d") >= r.get("negative_events_30d", 3),
    }
    tokens = d["flags"].map(lambda s: {t for t in str(s).split(";") if t})
    for tok in ("recent_ipo", "results_soon", "fundamentals_behind_nse", "split_bonus_soon"):
        rules[tok] = tokens.map(lambda s, t=tok: t in s)
    mat = pd.DataFrame({k: v.fillna(False).astype(bool) for k, v in rules.items()})
    return mat.apply(lambda row: ";".join(k for k, v in row.items() if v), axis=1), mat.sum(axis=1)


def add_screener_components(d, cfg, vcomp, qcomp, gcomp, section="screener_components", prefix="sr_"):
    """Config-driven ratios from the Tapetide screener (sr_<name> columns joined by merge_reference.py).
    Each entry lists candidate ratio names; the first one with data is used. Missing ratios are skipped, never an error.
    They join the valuation / quality / growth blocks as OPTIONAL components. Returns (used, not found)."""
    blocks = {"valuation": (vcomp, "valuation_nonfinancial", "valuation_financial"),
              "quality": (qcomp, "quality_nonfinancial", "quality_financial"),
              "growth": (gcomp, "growth", "growth")}
    used, missing = [], []
    opt = list(cfg.get("optional_components", []))
    for name, sp in (cfg.get(section) or {}).items():
        wt = sp.get("weight", 0)
        if not wt:
            continue
        col = next((f"{prefix}{n}" for n in sp["names"]
                    if f"{prefix}{n}" in d.columns and num(d, f"{prefix}{n}").notna().any()), None)
        if col is None:
            missing.append(name)
            continue
        x = num(d, col)
        if sp.get("positive_only"):
            x = x.where(x > 0)
        if sp.get("derive") == "pe_vs_hist":                    # % cheaper than the stock's own historical P/E
            x = (1 - d["pe_used"] / x.where(x > 0)) * 100
        if sp.get("clip"):
            x = x.clip(*sp["clip"])
        if sp.get("nonfinancial_only"):
            x = x.where(~d["is_fin"])
        d[f"scr_{name}"] = x
        comps, key_n, key_f = blocks[sp["block"]]
        comps[name] = (f"scr_{name}", bool(sp["higher"]))
        cfg[key_n][name] = wt
        if sp.get("financial") and key_f != key_n:
            cfg[key_f][name] = sp.get("weight_financial", wt)
        opt.append(name)
        used.append(f"{name}<-{col}")
    cfg["optional_components"] = opt
    return used, missing


# =============================================================== main pipeline
def rank(df, cfg, include_loss=False):
    cfg = copy.deepcopy(cfg)                  # screener components add weights; never touch the caller's config
    d = prepare(df, cfg)
    eps = d["eps_used"]
    loss = (eps <= 0) if not include_loss else pd.Series(False, index=d.index)
    pool = d["eligible"] & ~loss
    add_peer_median(d, pool, cfg)

    vcomp = {"pe": ("pe_used", False), "ev_ebitda": ("ev_ebitda_v", False), "peg": ("peg_v", False),
             "pb": ("pb_v", False), "peer_discount": ("peer_discount", True),
             "fwd_pe": ("fwd_pe_v", False), "target_upside": ("target_upside_v", True)}
    qcomp = {"roe_3y": ("roe_3y", True), "roe_ttm": ("roe_ttm", True), "roce_ttm": ("roce_v", True),
             "opm_trend": ("opm_trend", True), "de_ratio": ("de_v", False), "interest_coverage": ("icr_v", True),
             "cfo_to_pat": ("cfo_v", True), "promoter_pct": ("promoter_v", True), "promoter_chg_q": ("promoter_chg_v", True),
             "promoter_pledge": ("pledge_v", False), "piotroski": ("piotroski_v", True), "altman_z": ("altman_v", True)}
    gcomp = {k: (k, True) for k in GRO}
    used_scr, missing_scr = add_screener_components(d, cfg, vcomp, qcomp, gcomp)
    used_hist, missing_hist = add_screener_components(d, cfg, vcomp, qcomp, gcomp, "history_components", "hm_")
    if used_hist or missing_hist:
        log.info("history metrics used in ranking (%d): %s%s", len(used_hist), "; ".join(used_hist) or "none",
                 f" | not found: {', '.join(missing_hist)} (run history_metrics.py)" if missing_hist else "")
    if used_scr or missing_scr:
        log.info("screener ratios used in ranking (%d): %s", len(used_scr), "; ".join(used_scr) or "none")
        if missing_scr:
            log.info("screener ratios configured but NOT found in the data (%d): %s  "
                     "(check column names: sr_* columns in fundamentals_enriched.csv)", len(missing_scr), ", ".join(missing_scr))
    for k, (col, _) in {**vcomp, **qcomp, **gcomp}.items():
        if col not in d.columns:
            d[col] = np.nan
        d[col] = pd.to_numeric(d[col], errors="coerce")

    vs, qs, gs = (component_scores(d, c, pool, cfg) for c in (vcomp, qcomp, gcomp))
    wv_n, wv_f = dict(cfg["valuation_nonfinancial"]), dict(cfg["valuation_financial"])
    if "pe_percentile_5y" in d.columns:          # own-history valuation, used automatically once it exists
        vs["pe_hist"] = (100 - num(d, "pe_percentile_5y")).where(pool)
        wv_n["pe_hist"] = wv_f["pe_hist"] = cfg["valuation_history_weight"]
    mc = cfg["min_component_coverage"]
    opt = set(cfg.get("optional_components", []))
    val, val_cov = weighted(vs, wv_n, d["is_fin"], wv_f, mc, opt)
    qual, qual_cov = weighted(qs, cfg["quality_nonfinancial"], d["is_fin"], cfg["quality_financial"], mc, opt)
    gro, gro_cov = weighted(gs, cfg["growth"], d["is_fin"], cfg["growth"], mc, opt)
    all_scores = pd.concat([vs, qs, gs], axis=1)
    d["extras_components"] = all_scores[[c for c in opt if c in all_scores.columns]].notna().sum(axis=1).where(pool)

    cov = {"valuation": val_cov, "quality": qual_cov, "growth": gro_cov}
    conf, notes = confidence(d, cov, cfg)
    cw = cfg["composite"]
    sc = pd.concat([val, qual, gro], axis=1)
    w = pd.Series([cw["valuation"], cw["quality"], cw["growth"]], index=sc.columns)
    base = (sc.fillna(0) * w).sum(axis=1) / (sc.notna() * w).sum(axis=1).replace(0, np.nan)
    cwt = cfg["confidence_weight"]
    composite = base * (1 - cwt + cwt * conf / 100)

    status = pd.Series("ranked", index=d.index)
    status[loss & d["eligible"]] = "excluded: loss-making (no P/E)"
    status[~d["eligible"]] = "excluded: " + df.loc[~d["eligible"], "exclude_reason"].fillna("not eligible").astype(str).str[:60] \
        if "exclude_reason" in df.columns else "excluded: not eligible"
    status[(status == "ranked") & val.isna()] = "not ranked: not enough valuation data"
    ranked = status == "ranked"
    composite = composite.where(ranked)

    d["valuation_score"], d["quality_score"], d["growth_score"] = val.where(pool), qual.where(pool), gro.where(pool)
    d["confidence"] = conf.where(pool)
    d["composite"] = composite
    d["rank_status"] = status
    d["rank"] = composite.rank(ascending=False, method="min")
    grp = d["peer_group"].where(d["peer_group"] != "Unclassified")
    d["rank_in_sector"] = composite.groupby(grp).rank(ascending=False, method="min")
    d["sector_ranked"] = composite.groupby(grp).transform("count")
    d["red_flags"], d["red_flag_count"] = red_flags(d, cfg)
    d["red_flags"] = d["red_flags"].where(pool, "")

    comps = pd.concat([vs.add_prefix("v_"), qs.add_prefix("q_"), gs.add_prefix("g_")], axis=1)
    comps["val_cov"], comps["qual_cov"], comps["growth_cov"] = val_cov, qual_cov, gro_cov
    comps["confidence_notes"] = notes
    comps.insert(0, "symbol", d["symbol"])
    d.attrs["cfg"] = cfg
    return d, comps


OUT_COLS = ["symbol", "name", "peer_group", "rank", "rank_in_sector", "sector_ranked", "rank_status", "composite",
            "valuation_score", "quality_score", "growth_score", "confidence", "red_flag_count", "red_flags", "flags",
            "close", "close_date", "pe_used", "one_off_adjusted", "peer_pe_median", "peer_discount_pct", "pb", "ev_ebitda",
            "peg_v", "roe_ttm", "roe_3y", "roce_ttm", "opm_latest", "opm_trend", "de_ratio", "cfo_to_pat", "pat_growth",
            "growth_consistency", "eps_cagr_3y", "promoter_pct", "pledge_pct_of_promoter", "pledge_pct_of_total",
            "pledged_value_cr", "depository_pledge_pct", "next_results_date", "next_results_confirmed",
            "days_to_results", "avg_traded_value_20d_cr", "attention_count",
            "extras_components", "fc_next_eps_est", "fc_fwd_pe", "fc_eps_growth_est_pct", "fc_rev_growth_est_pct",
            "fc_last_eps_surprise_pct", "fc_surprise_beats_4", "fc_analyst_count", "fc_target_mean", "fc_target_upside_pct",
            "sr_piotroski", "sr_altman_z", "ev_days_to_result", "ev_negative_30d", "ev_positive_30d", "ev_corp_actions_90d"]


def drop_empty(df, keep=("symbol",), label=""):
    """Drop columns with no value in any row (all blank / NaN / empty text). Columns in `keep` always stay."""
    blank = df.isna() | (df.astype(str).apply(lambda c: c.str.strip()) == "")
    empty = [c for c in df.columns if blank[c].all() and c not in keep]
    if empty:
        log.info("%s: dropped %d completely empty columns: %s", label, len(empty), ", ".join(empty))
    return df.drop(columns=empty)


def explain(d, comps, cfg, symbol):
    sym = symbol.upper()
    if sym not in set(d["symbol"]):
        sys.exit(f"{sym} not in the table")
    i = d.index[d["symbol"] == sym][0]
    r, c = d.loc[i], comps.loc[i]
    print(f"\n===== {sym}  {r.get('name', '')} =====")
    print(f"status: {r['rank_status']} | rank {r['rank']:.0f} | in sector {r['rank_in_sector']} of {r['sector_ranked']} "
          f"| peer group: {r['peer_group']}")
    print(f"composite {r['composite']:.1f} = valuation {r['valuation_score']:.1f} / quality {r['quality_score']:.1f} / "
          f"growth {r['growth_score']:.1f}, x confidence {r['confidence']:.0f}")
    seg = "financial" if r["is_fin"] else "nonfinancial"
    for label, prefix, key in (("VALUATION", "v_", f"valuation_{seg}"), ("QUALITY", "q_", f"quality_{seg}"), ("GROWTH", "g_", "growth")):
        print(f"\n{label}")
        for name, wt in cfg[key].items():
            s = c.get(prefix + name, np.nan)
            print(f"   {name:20} weight {wt:4.2f}   score {s:5.1f}" if pd.notna(s) else f"   {name:20} weight {wt:4.2f}   (no data)")
    print("\nconfidence penalties:", c["confidence_notes"] or "none")
    print("red flags           :", r["red_flags"] or "none")


def join_history(df, cfg, day):
    """Add the hm_* columns of history_metrics.csv (history_metrics.py) when the file exists. Never an error."""
    path = (cfg.get("history_metrics") or {}).get("csv", "market_data/{date}/history_metrics.csv")
    p = Path(path.replace("{date}", day or ""))
    if not day or not p.exists():
        log.info("no %s -> history metrics skipped", p)
        return df
    h = pd.read_csv(p)
    h["symbol"] = h["symbol"].astype(str).str.strip().str.upper()
    h = h.drop_duplicates("symbol").set_index("symbol")
    key = df["symbol"].astype(str).str.strip().str.upper()
    out = df.drop(columns=[c for c in df.columns if c.startswith("hm_")]).copy()
    for c in (c for c in h.columns if c.startswith("hm_")):
        out[c] = key.map(h[c]).values
    log.info("history metrics joined from %s: %d of %d stocks matched", p, int(out["hm_hist_sessions"].notna().sum()), len(out))
    return out


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    ap = argparse.ArgumentParser(description="Rank stocks on valuation, quality and growth")
    ap.add_argument("--date", help="YYYY-MM-DD (default: latest folder with fundamentals_enriched.csv)")
    ap.add_argument("--input", help="input CSV (default market_data/<date>/fundamentals_enriched.csv)")
    ap.add_argument("--config", default="ranking_config.yaml")
    ap.add_argument("--out", help="ranking CSV (default market_data/<date>/fundamental_ranking.csv)")
    ap.add_argument("--top", type=int, default=20, help="rows printed to the console (default 20)")
    ap.add_argument("--sector", help="print only this peer group")
    ap.add_argument("--explain", metavar="SYMBOL", help="show the component scores behind one stock's rank")
    ap.add_argument("--include-loss-makers", action="store_true")
    ap.add_argument("--peer-weight", type=float)
    ap.add_argument("--min-peers", type=int)
    a = ap.parse_args()

    cfg = yaml.safe_load(open(a.config, encoding="utf-8"))
    if a.peer_weight is not None:
        cfg["peers"]["peer_weight"] = a.peer_weight
    if a.min_peers is not None:
        cfg["peers"]["min_peers"] = a.min_peers
    day = a.date or latest_date()
    if not a.input and not day:
        sys.exit("No folder with fundamentals_enriched.csv found. Run merge_reference.py first.")
    inp = Path(a.input) if a.input else ROOT / day / "fundamentals_enriched.csv"
    if not inp.exists():
        sys.exit(f"Input not found: {inp}")
    df = pd.read_csv(inp)
    df = join_history(df, cfg, day)
    d, comps = rank(df, cfg, a.include_loss_makers)

    if a.explain:
        return explain(d, comps, d.attrs.get("cfg", cfg), a.explain)

    out_dir = Path(a.out).parent if a.out else inp.parent
    out = Path(a.out) if a.out else out_dir / "fundamental_ranking.csv"
    cols = [c for c in OUT_COLS if c in d.columns] + [c for c in d.columns if c.startswith("scr_")] \
        + [c for c in d.columns if c.startswith("hm_")]
    res = d[cols].rename(columns={"peg_v": "peg"}).sort_values(["rank", "symbol"], na_position="last")
    core = ("symbol", "name", "peer_group", "rank", "rank_status", "composite", "valuation_score", "quality_score",
            "growth_score", "confidence", "red_flag_count", "red_flags", "pe_used")
    res = drop_empty(res.round(2), keep=core, label="fundamental_ranking")
    res.to_csv(out, index=False)
    drop_empty(comps.round(1), label="fundamental_ranking_components").to_csv(
        out.with_name("fundamental_ranking_components.csv"), index=False)

    ranked = d["rank_status"] == "ranked"
    log.info("%d stocks: %d ranked | %s", len(d), int(ranked.sum()),
             "; ".join(f"{n} {k}" for k, n in d.loc[~ranked, "rank_status"].str.replace(r":.*", "", regex=True).value_counts().items()) or "none excluded")
    log.info("Saved %s and %s", out, out.with_name("fundamental_ranking_components.csv"))

    show = res[res["rank_status"] == "ranked"]
    if a.sector:
        show = show[show["peer_group"].str.lower() == a.sector.lower()]
    view = ["rank", "symbol", "peer_group", "composite", "valuation_score", "quality_score", "growth_score", "confidence", "red_flag_count", "pe_used", "red_flags"]
    pd.set_option("display.width", 250)
    pd.set_option("display.max_colwidth", 48)
    print("\nTop", min(a.top, len(show)), "\n" + show[view].head(a.top).round(1).to_string(index=False))


if __name__ == "__main__":
    main()