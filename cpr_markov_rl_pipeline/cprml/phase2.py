"""Phase 2: HMM regimes + Markov filter (Variant B) against plain CPR rules (Variant A).

For each fold, B's settings are picked on the validation year only (FR-VAL-02) from config variant_b.grid, by daily
Sharpe; the chosen settings then run once on the fold's test year. The three test years together form the
out-of-sample record that goes through the acceptance gate (section 8.5). Y10 is not touched.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import logging
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from . import data, markov, regime
from . import report as Rp
from . import validate as V

log = logging.getLogger(__name__)


def regimes_cached(cfg: dict, feats: pd.DataFrame, refresh: bool = False) -> tuple[pd.DataFrame, list[dict]]:
    key = hashlib.sha256(json.dumps([cfg["cpr"], cfg["data"], cfg["regime"]], sort_keys=True).encode()).hexdigest()[:10]
    out = C.path(cfg, "model_dir") / f"regimes_{key}.parquet"
    fj = out.with_suffix(".fits.json")
    if out.exists() and fj.exists() and not refresh:
        return pd.read_parquet(out), json.loads(fj.read_text())
    obs = regime.period_obs(cfg, feats, data.prices(cfg))
    reg, fits = regime.regimes(cfg, obs)
    reg.to_parquet(out, index=False)
    fj.write_text(json.dumps(fits, default=str, indent=1))
    return reg, fits


def _grid(cfg: dict) -> list[dict]:
    g = cfg["variant_b"]["grid"]
    keys = list(g)
    return [dict(zip(keys, v)) for v in itertools.product(*(g[k] for k in keys))]


def _sharpe(d: pd.Series) -> float:
    sd = d.std()
    return float(d.mean() / sd) if sd > 0 else np.nan


def run(cfg: dict, refresh: bool = False) -> dict:
    t0 = time.time()
    tf = cfg["cpr"]["timeframe"]
    val = cfg["validation"]
    seed = val["seed"]
    feats = B.features(cfg)
    cand = B.candidates(cfg, feats, refresh)
    sessions = data.calendar(cfg)
    reg, fits = regimes_cached(cfg, feats, refresh)
    cand = markov.attach(cand, reg)
    cand = cand.join(markov.hit_rates(cand, cfg))
    years = list(range(1, cfg["years"]["count"]))
    cand = cand[V.period_mask(cfg, cand["date"], years)].reset_index(drop=True)
    cyear = C.year_of(cfg, cand["date"]).values
    cal_of = {y: V.calendar(sessions, cfg, [y]) for y in years}
    daily = lambda sel, y: B.daily_returns(sel[C.year_of(cfg, sel["date"]).values == y], cal_of[y], sessions)  # noqa: E731

    selA = V.variant_a(cand, cfg)
    grid = _grid(cfg)
    selB_all = [V.variant_b(cand, cfg, p) for p in grid]
    pool = cand[cand["entry_type"].eq("tc")]
    min_val_trades = cfg["variant_b"].get("min_validation_trades", 30)

    fold_rows, tune_rows, trial_sharpes = [], [], []
    oos = {"A": [], "B": [], "A15": [], "B15": []}
    test_sel = {"A": [], "B": []}
    rand_pct, years_won = [], 0
    for f in C.folds(cfg):
        yv, yt = f["validate"], f["test"]
        scores = []
        for i, p in enumerate(selB_all):
            s = p[C.year_of(cfg, p["date"]).values == yv]
            sh = _sharpe(daily(p, yv)) if s["traded"].sum() >= min_val_trades else np.nan
            scores.append(sh)
            tune_rows.append({"fold": f["name"], **{k: str(v) for k, v in grid[i].items()},
                              "val trades": int(s["traded"].sum()), "val Sharpe (ann.)": sh * np.sqrt(250)})
        trial_sharpes += [s for s in scores if s == s]
        best = int(np.nanargmax(scores))
        sb = selB_all[best]
        sbt, sat = sb[C.year_of(cfg, sb["date"]).values == yt], selA[C.year_of(cfg, selA["date"]).values == yt]
        dB, dA = daily(sb, yt), daily(selA, yt)
        mB, mA = B.metrics(sbt, dB), B.metrics(sat, dA)
        counts = sbt.groupby("date").size()
        R = V.random_daily(pool, counts, cal_of[yt], val["random_runs"], seed + yt, sessions)
        totB = float(np.prod(1 + dB.values) - 1)
        rp = 100 * float((np.prod(1 + R, axis=1) - 1 < totB).mean())
        rand_pct.append(rp)
        years_won += int(mB["total_return"] > mA["total_return"])
        oos["A"].append(dA)
        oos["B"].append(dB)
        s15b, s15a = B.finish(sbt, cfg, stress=1.5), B.finish(sat, cfg, stress=1.5)
        oos["B15"].append(B.daily_returns(s15b, cal_of[yt], sessions))
        oos["A15"].append(B.daily_returns(s15a, cal_of[yt], sessions))
        test_sel["A"].append(sat)
        test_sel["B"].append(sbt)
        fold_rows.append({"fold": f["name"], "test": f"Y{yt}", "chosen": json.dumps(grid[best]),
                          "val Sharpe": scores[best] * np.sqrt(250),
                          "B trades": mB["trades"], "B exp R": mB["exp_R"], "B return %": 100 * mB["total_return"],
                          "B Sharpe": mB["sharpe"], "B max DD %": 100 * mB["max_drawdown"],
                          "A trades": mA["trades"], "A exp R": mA["exp_R"], "A return %": 100 * mA["total_return"],
                          "A Sharpe": mA["sharpe"], "B pct vs random": rp})
    dB, dA = pd.concat(oos["B"]), pd.concat(oos["A"])
    boot = V.block_bootstrap((dB - dA).values, val["bootstrap_block"], val["bootstrap_resamples"], seed)
    dsr = V.deflated_sharpe(dB.values, trial_sharpes)
    sw, n_both = V.stocks_won(pd.concat(test_sel["B"]), pd.concat(test_sel["A"]))
    stress = float((pd.concat(oos["B15"]) - pd.concat(oos["A15"])).mean() * 1e4)
    g = V.gate(boot, dsr, years_won, len(oos["B"]), sw, B.max_drawdown(dB), B.max_drawdown(dA), stress, rand_pct)
    accepted = bool(g["pass"].dropna().all())

    # ---- diagnostics: calibration of the online tables (every TC fill, Y2-Y9: tables have history by then)
    f = cand[cand["entry_type"].eq("tc") & cand["traded"] & cand["ev_R"].notna() & (cyear >= 2)].copy()
    f["actual_t1"] = f["exit_reason"].eq("t1")
    f["p_t1 bin"] = pd.qcut(f["p_t1"], 10, duplicates="drop").astype(str)
    calib = f.groupby("p_t1 bin", sort=False).agg(trades=("R_net", "size"), mean_p_t1=("p_t1", "mean"),
                                                  actual_t1=("actual_t1", "mean")).reset_index().sort_values("mean_p_t1")
    f["ev bin"] = pd.qcut(f["ev_R"], 10, duplicates="drop").astype(str)
    calib_ev = f.groupby("ev bin", sort=False).agg(trades=("R_net", "size"), mean_ev_R=("ev_R", "mean"),
                                                   actual_R_net=("R_net", "mean")).reset_index().sort_values("mean_ev_R")
    by_cell = f.groupby("cell").agg(trades=("R_net", "size"), p_t1=("p_t1", "mean"), actual_t1=("actual_t1", "mean"),
                                    p_t2=("p_t2", "mean"), actual_t2=("reach_t2", "mean"), ev_R=("ev_R", "mean"),
                                    actual_R=("R_net", "mean")).reset_index()
    by_band = f.groupby("rr_band").agg(trades=("R_net", "size"), rr_t1=("rr_t1", "mean"), p_t1=("p_t1", "mean"),
                                       actual_t1=("actual_t1", "mean"), ev_R=("ev_R", "mean"), actual_R_gross=("R_gross", "mean"),
                                       actual_R=("R_net", "mean")).reset_index().sort_values("rr_t1")
    by_reg = f.groupby("prev_regime").agg(trades=("R_net", "size"), actual_t1=("actual_t1", "mean"),
                                          actual_R=("R_net", "mean")).reset_index()
    s0, e0 = C.span(cfg, 1, 5)
    trans = markov.transitions(feats, reg, s0, e0).round(3).reset_index()
    fit_tab = pd.DataFrame(fits)

    out_dir = C.path(cfg, "model_dir") / "reports"
    meta = {"config_hash": C.config_hash(cfg), "seed": seed, "grid_size": len(grid), "trials": len(trial_sharpes),
            "hmm_fits": len(fits), "runtime_s": round(time.time() - t0), "accepted": accepted}
    md = [f"# Phase 2 ({tf} CPR): HMM regime + Markov filter (Variant B) vs plain CPR (Variant A)\n",
          f"Run {pd.Timestamp.now():%Y-%m-%d %H:%M}. Config {meta['config_hash']}, seed {seed}. Y10 not used.\n",
          f"**Result: B {'replaces' if accepted else 'does not replace'} A** (all applicable gate checks must pass).\n",
          "## Acceptance gate (test years Y7-Y9 together)\n", Rp.md_table(g),
          f"\nStocks compared for check 5: {n_both}. Deflated Sharpe uses all {len(trial_sharpes)} validation trials.\n",
          "## Folds: settings chosen on the validation year, then run once on the test year\n",
          Rp.md_table(pd.DataFrame(fold_rows), "{:.2f}"),
          "\n## Are the Markov probabilities right? (online tables, every TC fill Y2-Y9)\n### P(T1) deciles\n",
          Rp.md_table(calib, "{:.3f}"), "\n### Expected R deciles\n", Rp.md_table(calib_ev, "{:.3f}"),
          "\n### By R:R band\n", Rp.md_table(by_band, "{:.3f}"),
          "\n### By state and regime\n", Rp.md_table(by_cell, "{:.3f}"),
          "\n### By regime (previous period's filtered regime)\n", Rp.md_table(by_reg, "{:.3f}"),
          "\n## HMM refits (quarterly, 3-year window)\n", Rp.md_table(fit_tab, "{:.4f}"),
          "\n## Transition matrices per regime, train years of fold 1 (Y1-Y5)\n", Rp.md_table(trans, "{:.3f}"),
          f"\n```\n{json.dumps(meta, indent=1)}\n```\n"]
    (out_dir / f"phase2_variant_b_{tf}.md").write_text("\n".join(md), encoding="utf-8")
    Rp.to_excel(out_dir / f"phase2_variant_b_{tf}.xlsx", {
        "gate": g, "folds": pd.DataFrame(fold_rows), "tuning": pd.DataFrame(tune_rows), "calibration": calib,
        "calibration_ev": calib_ev, "by_band": by_band, "by_cell": by_cell, "hmm_fits": fit_tab, "transitions": trans,
        "B_test_trades": pd.concat(test_sel["B"]).drop(columns=[c for c in cand.columns if c.startswith("mtm") or c[3:].isdigit()]),
        "daily_oos": pd.DataFrame({"date": dB.index, "A": dA.values, "B": dB.values})})
    log.info("phase 2 done in %ss: accepted=%s", meta["runtime_s"], accepted)
    return meta
