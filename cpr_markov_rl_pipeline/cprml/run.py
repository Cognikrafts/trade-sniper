"""Command line.

  python -m cprml.run build            # panel, CPR features, candidate trades (cached in data/model)
  python -m cprml.run phase1           # Variant R and A on Y1..Y9, folds 1-3; report in data/model/reports
  python -m cprml.run phase1 --overlay config/strategy_weekly.yaml   # the same on weekly CPR
  python -m cprml.run phase2 --overlay config/strategy_weekly.yaml   # HMM + Markov (Variant B) vs A
  python -m cprml.run phase3 --overlay config/strategy_weekly.yaml   # + mood and event rules (B+G) vs B
  python -m cprml.run holdout --overlay config/strategy_weekly.yaml --run-once   # Y10, once, then locked
Y10 is never touched here (FR-VAL-03).
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import logging
import os
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import data
from . import config as C
from . import report as Rp
from . import validate as V

log = logging.getLogger("cprml")


def data_version(cfg: dict) -> str:
    files = sorted(glob.glob(str(C.ROOT / cfg["paths"]["prices_glob"]))) + [str(C.ROOT / cfg["paths"]["members"])]
    h = hashlib.sha256()
    for f in files:
        st = os.stat(f)
        h.update(f"{os.path.basename(f)}:{st.st_size}:{int(st.st_mtime)}".encode())
    return h.hexdigest()[:12]


def build(cfg: dict, refresh: bool) -> pd.DataFrame:
    f = B.features(cfg, refresh)
    return B.candidates(cfg, f, refresh)


def phase1(cfg: dict, refresh: bool = False) -> dict:
    t0 = time.time()
    cand = build(cfg, refresh)
    sessions = data.calendar(cfg)
    tf = cfg["cpr"]["timeframe"]
    lv = cfg["levels"]
    val = cfg["validation"]
    seed = val["seed"]
    years = list(range(1, cfg["years"]["count"]))                 # Y1..Y9, never the holdout
    sel = V.variant_a(cand, cfg)
    sel = sel[V.period_mask(cfg, sel["date"], years)]
    pool = cand[cand["entry_type"] == cfg["variant_a"]["entry_type"]]
    yr = C.year_of(cfg, sel["date"]).values
    rows, fold_rows, stress_rows = [], [], []
    daily_all = []
    for y in years:
        cal = V.calendar(sessions, cfg, [y])
        s = sel[yr == y]
        d = B.daily_returns(s, cal, sessions)
        daily_all.append(d.rename("A"))
        rows.append(Rp.metric_row(f"Y{y}", B.metrics(s, d)))
    daily_A = pd.concat(daily_all)
    for f in C.folds(cfg):
        for role in ("validate", "test"):
            y = f[role]
            cal = V.calendar(sessions, cfg, [y])
            s = sel[yr == y]
            dA = daily_A.reindex(cal).fillna(0)
            counts = s.groupby("date").size()
            R = V.random_daily(pool, counts, cal, val["random_runs"], seed + y, sessions)
            tot_R = np.prod(1 + R, axis=1) - 1
            tot_A = float(np.prod(1 + dA.values) - 1)
            bs = V.block_bootstrap(dA.values - R.mean(axis=0), val["bootstrap_block"], val["bootstrap_resamples"], seed)
            fold_rows.append({"fold": f["name"], "role": role, "year": f"Y{y}", "A trades": int(s["traded"].sum()),
                              "A return %": 100 * tot_A, "R median return %": 100 * np.median(tot_R),
                              "R 95th pct %": 100 * np.percentile(tot_R, 95),
                              "A percentile vs R": 100 * (tot_R < tot_A).mean(),
                              "A-R mean bp/day": bs["mean_bp"], "CI lo": bs["ci_lo_bp"], "CI hi": bs["ci_hi_bp"]})
    for k in (1.0, 1.5, 2.0):
        s = B.finish(sel, cfg, stress=k)
        cal = V.calendar(sessions, cfg, years)
        m = B.metrics(s, B.daily_returns(s, cal, sessions))
        stress_rows.append({"cost x": k, "exp R": m["exp_R"], "return % (Y1-Y9)": 100 * m["total_return"],
                            "Sharpe": m["sharpe"]})
    t = sel[sel["traded"]]
    test_years = [f["test"] for f in C.folds(cfg)]
    tt = t[np.isin(C.year_of(cfg, t["date"]).values, test_years)]
    need = V.min_trades_for(0.1, float(t["R_net"].std()))
    by = lambda col: (t.groupby(col).agg(trades=("R_net", "size"), exp_R=("R_net", "mean"),  # noqa: E731
                                         win=("R_net", lambda r: (r > 0).mean())).reset_index())
    out_dir = C.path(cfg, "model_dir") / "reports"
    out_dir.mkdir(parents=True, exist_ok=True)
    meta = {"config_hash": C.config_hash(cfg), "data_version": data_version(cfg), "seed": seed,
            "candidates": len(cand), "runtime_s": round(time.time() - t0)}
    pool_all = pool[V.period_mask(cfg, pool["date"], years) & pool["traded"]]
    hold_txt = "exit at the close (intraday costs)" if lv["max_hold_days"] == 1 else (
        f"orders live {lv.get('entry_window_days', 1)} sessions from the period's first session, exit after "
        f"{lv['max_hold_days']} sessions from the fill at the latest (delivery costs; intraday when closed on the fill day)")
    md = [f"# Phase 1 ({tf} CPR): plain CPR rules (Variant A) vs random entries (Variant R)\n",
          f"Run {pd.Timestamp.now():%Y-%m-%d %H:%M}. Config {meta['config_hash']}, data {meta['data_version']}, "
          f"seed {seed}. Y10 (final holdout) not used.\n",
          f"Setup: {tf} CPR, long only, point-in-time Nifty 500 (EQ, 20-day median turnover >= Rs 5 cr), entry at TC, "
          f"SL = tighter of BC-{lv['sl_buffer_atr']} ATR / Entry-{lv['sl_atr_mult']} ATR (floor {lv['min_risk_atr']} "
          f"daily ATR), T1 = R1, all out at T1, {hold_txt}. A: CPR higher/inside than the previous period's, narrow "
          f"width (< {cfg['cpr']['narrow_pct']:.0%} pct of the stock's last {cfg['cpr']['width_window']} periods), "
          "previous period's close above its CPR; top 5 narrowest, max 2 per sector. R: same number of orders per "
          f"decision day drawn at random from all TC candidates ({len(pool_all):,} filled, {val['random_runs']} runs).\n",
          "## Variant A by year\n", Rp.md_table(pd.DataFrame(rows), "{:.2f}"),
          "\n## Folds: A against random entries (FR-VAL-05/06)\n", Rp.md_table(pd.DataFrame(fold_rows), "{:.2f}"),
          "\n## Cost stress (FR-COST-04)\n", Rp.md_table(pd.DataFrame(stress_rows), "{:.3f}"),
          f"\n## Sample size (FR-VAL-09)\nA trades in the fold test years (Y7-Y9): {len(tt):,}. "
          f"Trades needed to detect a 0.1R difference at this R spread (sd {t['R_net'].std():.2f}): {need:,}.\n",
          "## Breakdowns (Y1-Y9)\n### Exit reason\n", Rp.md_table(by("exit_reason"), "{:.3f}"),
          "\n### Sector\n", Rp.md_table(by("sector").sort_values("trades", ascending=False), "{:.3f}"),
          "\n### CPR relation\n", Rp.md_table(by("relation"), "{:.3f}"),
          "\n### All TC candidates by width class and prev position (unselected universe, Y1-Y9)\n",
          Rp.md_table(pool_all.groupby(["width_class", "prev_pos"]).agg(
              trades=("R_net", "size"), exp_R=("R_net", "mean"), win=("R_net", lambda r: (r > 0).mean())).reset_index(), "{:.3f}"),
          f"\n```\n{json.dumps(meta, indent=1)}\n```\n"]
    (out_dir / f"phase1_variant_a_{tf}.md").write_text("\n".join(md), encoding="utf-8")
    Rp.to_excel(out_dir / f"phase1_variant_a_{tf}.xlsx", {
        "trades": sel.drop(columns=[c for c in sel.columns if c.startswith("mtm") or c[3:].isdigit()]),
        "daily_A": daily_A.rename_axis("date").reset_index(), "years": pd.DataFrame(rows),
        "folds": pd.DataFrame(fold_rows), "cost_stress": pd.DataFrame(stress_rows)})
    (out_dir / f"phase1_meta_{tf}.json").write_text(json.dumps({**meta, "config": cfg}, indent=1, default=str))
    log.info("phase 1 done in %ss", meta["runtime_s"])
    return meta


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "phase1", "phase2", "phase3", "holdout"])
    ap.add_argument("--config")
    ap.add_argument("--run-once", action="store_true", help="confirm the one-time Y10 holdout run")
    ap.add_argument("--overlay", help="YAML merged over the config, e.g. config/strategy_weekly.yaml")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    cfg = C.load(a.config)
    if a.overlay:
        cfg = C.load(a.config, C.load(a.overlay))
    if a.cmd == "build":
        build(cfg, a.refresh)
    elif a.cmd == "phase1":
        phase1(cfg, a.refresh)
    elif a.cmd == "phase2":
        from . import phase2
        phase2.run(cfg, a.refresh)
    elif a.cmd == "phase3":
        from . import phase3
        phase3.run(cfg, a.refresh)
    else:
        if not a.run_once:
            ap.error("holdout runs Y10 once and locks it: add --run-once to confirm")
        from . import holdout
        holdout.run(cfg, data_version(cfg), refresh_regimes=a.refresh)


if __name__ == "__main__":
    main()
