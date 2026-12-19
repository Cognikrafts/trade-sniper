"""Final holdout (FR-VAL-03): Variant B (HMM regime + Markov filter) vs Variant A on Y10, run once.

Fixed before the run (nothing here may be changed after seeing the result):
- Fold: train Y4-Y8, validate Y9, test Y10. B's settings are the variant_b.grid combination with the best daily
  Sharpe on Y9 (at least min_validation_trades trades), exactly as in phase 2.
- Y10 decisions whose full order + hold window does not fit before the last available session are left out
  (for A, B and the random entries alike): their outcome is not known yet.
- Reported: B and A metrics, B's percentile among random entries, bootstrap CI of the daily difference,
  Deflated Sharpe over the Y9 trials, stocks won, drawdowns, 1.5x costs, and gate check 9 (B beats A on Y10).
The lock file is written BEFORE any Y10 number is computed; a second run is refused.
"""
from __future__ import annotations

import json
import logging
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from . import data, markov
from . import report as Rp
from . import validate as V
from .phase2 import _grid, _sharpe, regimes_cached

log = logging.getLogger(__name__)


def run(cfg: dict, data_version: str, refresh_regimes: bool = False) -> dict:
    t0 = time.time()
    lock = C.path(cfg, "holdout_lock")
    if lock.exists():
        raise V.HoldoutError(f"the holdout was already run: {lock.read_text()[:300]}")
    tf = cfg["cpr"]["timeframe"]
    val = cfg["validation"]
    seed = val["seed"]
    fold = [f for f in C.folds(cfg, include_holdout=True) if f.get("holdout")][0]
    yv, yt = fold["validate"], fold["test"]

    feats = B.features(cfg)
    cand = B.candidates(cfg, feats)
    sessions = data.calendar(cfg)
    reg, fits = regimes_cached(cfg, feats, refresh_regimes)
    cand = markov.attach(cand, reg)
    cand = cand.join(markov.hit_rates(cand, cfg))
    K = cfg["levels"].get("entry_window_days", 1) + cfg["levels"]["max_hold_days"] - 1
    complete = (cand["sess"] + K - 1) <= len(sessions) - 1
    years = [yv, yt]
    cand = cand[V.period_mask(cfg, cand["date"], years, holdout=True) & complete.values].reset_index(drop=True)
    cal_of = {y: V.calendar(sessions, cfg, [y], holdout=True) for y in years}
    last_dec = cand.loc[C.year_of(cfg, cand["date"]).values == yt, "date"].max()
    cal_of[yt] = cal_of[yt][cal_of[yt] <= sessions[min(sessions.get_loc(last_dec) + K - 1, len(sessions) - 1)]]
    daily = lambda sel, y: B.daily_returns(sel[C.year_of(cfg, sel["date"]).values == y], cal_of[y], sessions)  # noqa: E731

    # ---- choose B on Y9 only
    grid = _grid(cfg)
    sels = [V.variant_b(cand, cfg, p) for p in grid]
    min_tr = cfg["variant_b"].get("min_validation_trades", 30)
    scores = []
    for s in sels:
        sv = s[C.year_of(cfg, s["date"]).values == yv]
        scores.append(_sharpe(daily(s, yv)) if sv["traded"].sum() >= min_tr else np.nan)
    best = int(np.nanargmax(scores))
    chosen = grid[best]
    trials = [x for x in scores if x == x]

    # ---- lock first, then look
    info = {"run_at": pd.Timestamp.now().isoformat(timespec="seconds"), "variant": "B vs A", "timeframe": tf,
            "fold": fold["name"], "chosen_on_Y9": chosen, "Y9_sharpe_ann": scores[best] * np.sqrt(250),
            "config_hash": C.config_hash(cfg), "data_version": data_version,
            "last_session": str(sessions[-1].date()), "last_Y10_decision": str(pd.Timestamp(last_dec).date())}
    V.holdout_lock(cfg, info)
    log.info("holdout locked: %s", info)

    sb, sa = sels[best], V.variant_a(cand, cfg)
    sbt, sat = (s[C.year_of(cfg, s["date"]).values == yt] for s in (sb, sa))
    dB, dA = daily(sb, yt), daily(sa, yt)
    mB, mA = B.metrics(sbt, dB), B.metrics(sat, dA)
    pool = cand[cand["entry_type"].eq("tc")]
    R = V.random_daily(pool, sbt.groupby("date").size(), cal_of[yt], val["random_runs"], seed + yt, sessions)
    totB = float(np.prod(1 + dB.values) - 1)
    rp = 100 * float((np.prod(1 + R, axis=1) - 1 < totB).mean())
    boot = V.block_bootstrap((dB - dA).values, val["bootstrap_block"], val["bootstrap_resamples"], seed)
    dsr = V.deflated_sharpe(dB.values, trials)
    sw, n_both = V.stocks_won(sbt, sat)
    s15 = float((B.daily_returns(B.finish(sbt, cfg, stress=1.5), cal_of[yt], sessions)
                 - B.daily_returns(B.finish(sat, cfg, stress=1.5), cal_of[yt], sessions)).mean() * 1e4)
    g = V.gate(boot, dsr, int(mB["total_return"] > mA["total_return"]), 1, sw, B.max_drawdown(dB),
               B.max_drawdown(dA), s15, [rp])
    g.loc[g["#"] == 9, ["value", "pass"]] = [f"B {100 * mB['total_return']:.2f}% vs A {100 * mA['total_return']:.2f}%",
                                             bool(mB["total_return"] > mA["total_return"])]
    g.loc[g["#"] == 4, ["check", "value"]] = ["Holdout year won (Y10 only)",
                                              f"{int(mB['total_return'] > mA['total_return'])} of 1"]
    res = pd.DataFrame([{"variant": "B", **mB, "pct_vs_random": rp}, {"variant": "A", **mA, "pct_vs_random": np.nan}])
    for c in ("total_return", "max_drawdown"):
        res[c] = 100 * res[c]
    out_dir = C.path(cfg, "model_dir") / "reports"
    md = [f"# Final holdout (Y10, run once): Variant B vs Variant A, {tf} CPR\n",
          f"Run {info['run_at']}. Config {info['config_hash']}, data {data_version}. Locked in "
          f"`{lock.name}` before any Y10 number was computed.\n",
          f"Settings chosen on Y9 only (train Y4-Y8): `{json.dumps(chosen)}` (Y9 Sharpe {info['Y9_sharpe_ann']:.2f}).\n",
          f"Y10 = {cal_of[yt][0].date()} .. {cal_of[yt][-1].date()}; decisions after {info['last_Y10_decision']} "
          "are left out because their trades cannot finish by the last available session.\n",
          "## Result\n", Rp.md_table(res, "{:.3f}"),
          "\n## Gate checks on the holdout year\n", Rp.md_table(g),
          f"\nStocks compared for check 5: {n_both}. Deflated Sharpe over {len(trials)} Y9 trials.\n",
          f"\n```\n{json.dumps({**info, 'runtime_s': round(time.time() - t0)}, indent=1, default=str)}\n```\n"]
    (out_dir / f"holdout_y10_{tf}.md").write_text("\n".join(md), encoding="utf-8")
    drop = [c for c in sbt.columns if c.startswith("mtm") or c[3:].isdigit()]
    Rp.to_excel(out_dir / f"holdout_y10_{tf}.xlsx", {
        "result": res, "gate": g, "B_trades": sbt.drop(columns=drop), "A_trades": sat.drop(columns=drop, errors="ignore"),
        "daily": pd.DataFrame({"date": dB.index, "A": dA.values, "B": dB.values}),
        "y9_tuning": pd.DataFrame([{**{k: str(v) for k, v in p.items()}, "Y9 Sharpe": s * np.sqrt(250) if s == s else None}
                                   for p, s in zip(grid, scores)])})
    log.info("holdout done in %ss: B %.2f%% vs A %.2f%%", round(time.time() - t0), 100 * mB["total_return"],
             100 * mA["total_return"])
    return {"info": info, "result": res, "gate": g}
