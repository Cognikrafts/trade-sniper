"""Phase 3: global mood + event rules on top of Variant B (B+G), and on top of A (A+G, a diagnostic).

Per fold, on the validation year only (FR-VAL-02):
  1. B's settings are chosen exactly as in phase 2 (variant_b.grid, best daily Sharpe).
  2. The mood action (variant_g.mood_action) is chosen for B+G; event rules are always on (they are Must rules).
The test year is then run once. The three test years go through the acceptance gate against B (the ladder's
previous step). A+G against A is reported the same way, since B trades too little to judge mood on its own.
Y10 is not touched.
"""
from __future__ import annotations

import json
import logging
import time

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from . import data, events, markov, mood
from . import report as Rp
from . import validate as V
from .phase2 import _grid, _sharpe, regimes_cached

log = logging.getLogger(__name__)


def _pick(sels: list[pd.DataFrame], yv: int, cfg: dict, daily, min_trades: int) -> tuple[int, list[float]]:
    sc = []
    for s in sels:
        sv = s[C.year_of(cfg, s["date"]).values == yv]
        sc.append(_sharpe(daily(s, yv)) if sv["traded"].sum() >= min_trades else np.nan)
    if all(x != x for x in sc):
        return 0, sc
    return int(np.nanargmax(sc)), sc


def _compare(name_new: str, name_old: str, new_by_fold, old_by_fold, cfg, cand, cal_of, sessions, trials,
             daily) -> tuple[pd.DataFrame, list[dict], bool]:
    """Gate of `new` against `old` over the fold test years (new_by_fold / old_by_fold: [(fold, yt, sel)])."""
    val = cfg["validation"]
    pool = cand[cand["entry_type"].eq("tc")]
    rows, dn, do, n15, o15, rp, won, tn, to = [], [], [], [], [], [], 0, [], []
    for (fn, yt, sn), (_, _, so) in zip(new_by_fold, old_by_fold):
        snt, sot = sn[C.year_of(cfg, sn["date"]).values == yt], so[C.year_of(cfg, so["date"]).values == yt]
        a, b = daily(sn, yt), daily(so, yt)
        mn, mo = B.metrics(snt, a), B.metrics(sot, b)
        counts = snt.groupby("date").size()
        R = V.random_daily(pool, counts, cal_of[yt], val["random_runs"], val["seed"] + yt, sessions)
        tot = float(np.prod(1 + a.values) - 1)
        rp.append(100 * float((np.prod(1 + R, axis=1) - 1 < tot).mean()))
        won += int(mn["total_return"] > mo["total_return"])
        dn.append(a)
        do.append(b)
        sm_n = snt["size_mult"].values if "size_mult" in snt else 1.0
        sm_o = sot["size_mult"].values if "size_mult" in sot else 1.0
        n15.append(B.daily_returns(B.finish(snt, cfg, sm_n, stress=1.5), cal_of[yt], sessions))
        o15.append(B.daily_returns(B.finish(sot, cfg, sm_o, stress=1.5), cal_of[yt], sessions))
        tn.append(snt)
        to.append(sot)
        rows.append({"fold": fn, "test": f"Y{yt}",
                     f"{name_new} trades": mn["trades"], f"{name_new} exp R": mn["exp_R"],
                     f"{name_new} return %": 100 * mn["total_return"], f"{name_new} Sharpe": mn["sharpe"],
                     f"{name_new} max DD %": 100 * mn["max_drawdown"],
                     f"{name_old} trades": mo["trades"], f"{name_old} exp R": mo["exp_R"],
                     f"{name_old} return %": 100 * mo["total_return"], f"{name_old} Sharpe": mo["sharpe"],
                     f"{name_new} pct vs random": rp[-1]})
    DN, DO = pd.concat(dn), pd.concat(do)
    boot = V.block_bootstrap((DN - DO).values, val["bootstrap_block"], val["bootstrap_resamples"], val["seed"])
    dsr = V.deflated_sharpe(DN.values, trials)
    sw, _ = V.stocks_won(pd.concat(tn), pd.concat(to))
    stress = float((pd.concat(n15) - pd.concat(o15)).mean() * 1e4)
    g = V.gate(boot, dsr, won, len(dn), sw, B.max_drawdown(DN), B.max_drawdown(DO), stress, rp)
    return g, rows, bool(g["pass"].dropna().all())


def _by(f: pd.DataFrame, col: str) -> pd.DataFrame:
    return f.groupby(col, dropna=False).agg(trades=("R_net", "size"), t1_rate=("hit_t1_", "mean"),
                                            R_gross=("R_gross", "mean"), R_net=("R_net", "mean")).reset_index()


def run(cfg: dict, refresh: bool = False) -> dict:
    t0 = time.time()
    tf = cfg["cpr"]["timeframe"]
    val = cfg["validation"]
    feats = B.features(cfg)
    cand = B.candidates(cfg, feats, refresh)
    sessions = data.calendar(cfg)
    reg, _ = regimes_cached(cfg, feats, refresh)
    cand = markov.attach(cand, reg)
    cand = cand.join(markov.hit_rates(cand, cfg))
    mt = mood.table(cfg, feats, sessions)
    years = list(range(1, cfg["years"]["count"]))
    cand = cand[V.period_mask(cfg, cand["date"], years)].reset_index(drop=True)
    fl = events.flags(cand, cfg, sessions, mt)
    cand = cand.join(fl[["mood", "mood_class"]])
    cyear = C.year_of(cfg, cand["date"]).values
    cal_of = {y: V.calendar(sessions, cfg, [y]) for y in years}
    daily = lambda sel, y: B.daily_returns(sel[C.year_of(cfg, sel["date"]).values == y], cal_of[y], sessions)  # noqa: E731
    min_tr = cfg["variant_b"].get("min_validation_trades", 30)

    gridB = _grid(cfg)
    rulesB = [V.b_rules(cand, cfg, p) for p in gridB]
    selB = [B.select(cand, m, s, cfg) for m, s in rulesB]
    actions = cfg["variant_g"]["mood_action"]
    mA, sA = V.a_rules(cand, cfg)
    selA = B.select(cand, mA, sA, cfg)
    selAG = [V.variant_g(cand, cfg, mA, sA, fl, a) for a in actions]

    trialsBG, trialsAG, tune = [], [], []
    BG, Bf, AG, Af = [], [], [], []
    for f in C.folds(cfg):
        yv, yt = f["validate"], f["test"]
        bi, scB = _pick(selB, yv, cfg, daily, min_tr)
        trialsBG += [x for x in scB if x == x]
        selBG = [V.variant_g(cand, cfg, *rulesB[bi], fl, a) for a in actions]
        gi, scG = _pick(selBG, yv, cfg, daily, min_tr)
        ai, scA = _pick(selAG, yv, cfg, daily, min_tr)
        trialsBG += [x for x in scG if x == x]
        trialsAG += [x for x in scA if x == x]
        for a, x, y in zip(actions, scG, scA):
            tune.append({"fold": f["name"], "mood_action": a, "B+G val Sharpe": x * np.sqrt(250),
                         "A+G val Sharpe": y * np.sqrt(250)})
        log.info("%s: B=%s, B+G mood=%s, A+G mood=%s", f["name"], gridB[bi], actions[gi], actions[ai])
        BG.append((f["name"], yt, selBG[gi]))
        Bf.append((f["name"], yt, selB[bi]))
        AG.append((f["name"], yt, selAG[ai]))
        Af.append((f["name"], yt, selA))
        tune.append({"fold": f["name"], "mood_action": f"chosen: B={json.dumps(gridB[bi])}, B+G={actions[gi]}, "
                                                        f"A+G={actions[ai]}"})

    gBG, rBG, accBG = _compare("B+G", "B", BG, Bf, cfg, cand, cal_of, sessions, trialsBG, daily)
    gAG, rAG, accAG = _compare("A+G", "A", AG, Af, cfg, cand, cal_of, sessions, trialsAG, daily)

    # ---- diagnostics: does any market condition separate good weeks from bad? every TC fill Y1-Y9
    d = cand[cand["entry_type"].eq("tc") & cand["traded"]].join(fl.drop(columns=["mood", "mood_class"]))
    d["hit_t1_"] = d["exit_reason"].eq("t1")
    d["year"] = cyear[d.index]
    diag = {"mood_class": _by(d, "mood_class"), "mood": _by(d, "mood")}
    for s in mood.SIGNALS:
        diag[f"s_{s}"] = _by(d, f"s_{s}")
    for c in ("results_block", "policy_day", "high_vix"):
        diag[c] = _by(d, c)
    yr = d.pivot_table(index="year", columns="mood_class", values="R_net", aggfunc="mean").round(3).reset_index()
    cover = pd.DataFrame({
        "item": ["decision sessions with a mood score", "with all 6 signals", "risk_on share", "risk_off share",
                 "TC fills with results in window (blocked)", "TC fills on policy windows", "TC fills with VIX > level"],
        "value": [mt.loc[mt["date"].isin(cand["date"].unique()), "mood"].notna().mean(),
                  (mt.loc[mt["date"].isin(cand["date"].unique()), "mood_n"] == 6).mean(),
                  (fl["mood_class"] == "risk_on").mean(), (fl["mood_class"] == "risk_off").mean(),
                  d["results_block"].mean(), d["policy_day"].mean(), d["high_vix"].mean()]})

    out_dir = C.path(cfg, "model_dir") / "reports"
    meta = {"config_hash": C.config_hash(cfg), "seed": val["seed"], "trials_BG": len(trialsBG),
            "trials_AG": len(trialsAG), "runtime_s": round(time.time() - t0), "accepted_BG": accBG,
            "accepted_AG": accAG}
    md = [f"# Phase 3 ({tf} CPR): global mood + event rules (B+G)\n",
          f"Run {pd.Timestamp.now():%Y-%m-%d %H:%M}. Config {meta['config_hash']}, seed {val['seed']}. Y10 not used.\n",
          f"**Result: B+G {'replaces' if accBG else 'does not replace'} B. "
          f"A+G {'beats' if accAG else 'does not beat'} A** (all applicable gate checks must pass).\n",
          "Event rules always on: results in the trade window block the stock (meeting announced before 08:30 on the "
          "decision day); RBI / Budget / FOMC in the window and India VIX above the level halve the size. "
          "The gap rule (FR-EVT-04) is the simulator's cancel on the actual open.\n",
          "## Gate: B+G vs B (test years Y7-Y9)\n", Rp.md_table(gBG), "\n", Rp.md_table(pd.DataFrame(rBG), "{:.2f}"),
          "\n## Gate: A+G vs A (diagnostic)\n", Rp.md_table(gAG), "\n", Rp.md_table(pd.DataFrame(rAG), "{:.2f}"),
          "\n## Tuning on validation years\n", Rp.md_table(pd.DataFrame(tune), "{:.2f}"),
          "\n## Does the market context separate outcomes? (every TC fill, Y1-Y9, full size)\n",
          "Descriptive, over all years including the test years: read it as a diagnosis, not as evidence.\n",
          "### Coverage\n", Rp.md_table(cover, "{:.3f}"),
          "\n### Mood class\n", Rp.md_table(diag["mood_class"], "{:.3f}"),
          "\n### Mood class by year (R after costs)\n", Rp.md_table(yr, "{:.3f}"),
          "\n### Mood score\n", Rp.md_table(diag["mood"], "{:.3f}")]
    for s in mood.SIGNALS:
        md += [f"\n### Signal: {s}\n", Rp.md_table(diag[f"s_{s}"], "{:.3f}")]
    for c in ("results_block", "policy_day", "high_vix"):
        md += [f"\n### Event: {c}\n", Rp.md_table(diag[c], "{:.3f}")]
    md.append(f"\n```\n{json.dumps(meta, indent=1)}\n```\n")
    (out_dir / f"phase3_variant_bg_{tf}.md").write_text("\n".join(md), encoding="utf-8")
    drop = [c for c in cand.columns if c.startswith("mtm") or c[3:].isdigit()]
    Rp.to_excel(out_dir / f"phase3_variant_bg_{tf}.xlsx", {
        "gate_BG": gBG, "folds_BG": pd.DataFrame(rBG), "gate_AG": gAG, "folds_AG": pd.DataFrame(rAG),
        "tuning": pd.DataFrame(tune), "coverage": cover, **{f"by_{k}"[:31]: v for k, v in diag.items()},
        "mood_by_year": yr, "mood_daily": mt,
        "BG_test_trades": pd.concat([s[C.year_of(cfg, s["date"]).values == y] for _, y, s in BG]).drop(
            columns=[c for c in drop if c in BG[0][2].columns], errors="ignore")})
    log.info("phase 3 done in %ss: B+G accepted=%s, A+G accepted=%s", meta["runtime_s"], accBG, accAG)
    return meta
