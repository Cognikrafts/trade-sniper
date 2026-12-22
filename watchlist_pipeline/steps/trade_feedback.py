"""trade_feedback.py - learning loop for trade_plan.py (run from the folder that contains market_data/).

    python trade_feedback.py --config trade_plan.yaml --technical-config technical.yaml --date 2026-12-11 daily
    ...                                                                                                   seed

    resolve    replay every journal plan on the real bars that came after it  -> trade_model/trade_outcomes.csv
    backtest   historical plans + outcomes for the Stage-1 universe (3 years) -> trade_model/trade_backtest.csv
    calibrate  refit from outcomes + backtest                                 -> trade_model/calibration.yaml + report
    daily      resolve + calibrate            (trade_plan.py runs this itself before planning)
    seed       backtest + calibrate, twice     (first time, and every few weeks)

What is learned (shrunk toward the priors in trade_plan.yaml, so a few trades cannot swing it):
  1. vol_mult          realised forward moves vs simulated sigma
  2. drift coefficients ridge regression of 20-day forward returns on the features (de-meaned per date)
  3. Platt calibration of P(T1 before SL) and P(SL first)
  4. min_p_t1          selection p_t1 only: the threshold whose plans REALLY reached T1 >= target_t1_rate (70%);
                       selection edge: not tuned; the report shows predicted edge vs real T1 and R instead
  5. after_t1_mode     breakeven / t1 / trail: every plan is replayed with all three; the best average R wins
Every replay also records days_to_t1 and MFE / MAE (best / worst excursion in R) for the ML dataset.
"""
import argparse
import math
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import trade_engine as TE  # noqa: E402

OUTCOME_COLS = ["filled", "fill_day", "hit_t1", "hit_sl", "hit_t2", "exit_reason", "R_gross", "R_net", "days_held",
                "days_to_t1", "mfe_R", "mae_R", "t1_known", "complete", "fwd_logret", "fwd_complete"] \
    + [f"R_net_{m}" for m in TE.MODES] + [f"exit_{m}" for m in TE.MODES]
PLAN_COLS = ["run_date", "source", "coef_version", "symbol", "action", "order", "setup", "after_t1", "min_p_t1",
             "close", "atr", "entry", "sl", "t1", "t2", "qty", "qty_t1", "p_fill", "p_t1", "p_t1_raw", "p_sl",
             "p_sl_raw", "p_t2", "be_p_t1", "edge_p_t1", "ev_R", "cost_R", "score_R", "exp_days", "exp_days_t1", "p75_days_t1",
             "sigma_used", "vol_mult", "conviction"] + [f"x_{k}" for k in TE.FEATURES]


def outcome(plan, fut, cfg):
    """Replay with the plan's own after-T1 mode (main columns) and with every mode (R_net_<mode>, exit_<mode>)."""
    sc, cost, trail = cfg["simulation"], cfg["costs"]["round_trip_pct"], cfg["after_t1"]["trail_atr"]
    W, H = sc["entry_window_days"], sc["horizon_days"]
    mode = plan.get("after_t1") if plan.get("after_t1") in TE.MODES else cfg["after_t1"]["default"]
    res = TE.replay(plan, fut, W, H, cost, mode, trail)
    for m in TE.MODES:
        rm = res if m == mode else TE.replay(plan, fut, W, H, cost, m, trail)
        res[f"R_net_{m}"], res[f"exit_{m}"] = rm["R_net"], rm["exit_reason"]
    res["fwd_logret"], res["fwd_complete"] = TE.forward(plan["close"], fut, H)
    return res


# ============================================================================================ resolve live journal
def resolve(cfg, day):
    P = cfg["P"]
    if not P["journal"].exists():
        print("no journal yet")
        return
    j = pd.read_csv(P["journal"])
    store = TE.BarStore(day, j["symbol"].unique(), cfg["bars"]["max_sessions"])
    rows = []
    for _, p in j.iterrows():
        df = store.bars(p["symbol"])
        res = {c: np.nan for c in OUTCOME_COLS}
        if df is not None:
            fut = df[df["date"] > pd.Timestamp(p["run_date"])].reset_index(drop=True)
            res = outcome(p.to_dict(), fut, cfg)
        rows.append({**p.to_dict(), **res})
    out = apply_paper(pd.DataFrame(rows), cfg)
    out.to_csv(P["outcomes"], index=False)
    done = out["t1_known"].fillna(False).astype(bool) & out["filled"].fillna(False).astype(bool)
    print(f"resolved {len(out)} journal plans: {int(done.sum())} with a known T1/SL result "
          f"({int((out['source'] == 'paper').sum())} from paper trades)")


PAPER_MAP = ["filled", "hit_t1", "hit_sl", "hit_t2", "R_net", "days_to_t1", "mfe_R", "mae_R", "exit_reason"] \
    + [f"R_net_{m}" for m in TE.MODES]


def read_paper(cfg):
    f = cfg["P"].get("paper_outcomes")
    if not f or not f.exists():
        return None
    p = pd.read_csv(f)
    if p.empty:
        return None
    p["run_date"] = p["run_date"].astype(str)
    for c in ("filled", "hit_t1", "hit_sl", "hit_t2"):
        if c in p:
            p[c] = boolcol(p[c])
    return p


def apply_paper(out, cfg):
    """Replace the bar replay with the real paper outcome for watchlist plans that were paper-traded
    (tradelog's paper_outcomes.csv). Those rows get source 'paper'; journal rows not traded keep 'live'."""
    p = read_paper(cfg)
    if p is None or out.empty:
        return out
    wl = p[(p["source"] == "paper") & (p["status"].isin(["CLOSED", "EXPIRED"]))]
    wl = wl.drop_duplicates(["run_date", "symbol"], keep="last").set_index(["run_date", "symbol"])
    out = out.copy()
    out["run_date"] = out["run_date"].astype(str)
    n = 0
    for i, r in out.iterrows():
        key = (r["run_date"], r["symbol"])
        if key not in wl.index:
            continue
        q = wl.loc[key]
        for c in PAPER_MAP:
            if c in q.index:
                out.at[i, c] = q[c]
        out.at[i, "t1_known"] = True
        out.at[i, "complete"] = q["status"] == "CLOSED" or not bool(q["filled"])
        out.at[i, "source"] = "paper"
        n += 1
    return out


def external_report(cfg, day):
    """Other brokers' calls that were paper-traded: real results per source, and the model's own
    P(T1) at their levels (bootstrap of the stock's moves, no drift, through today's Platt)."""
    p = read_paper(cfg)
    if p is None:
        return []
    ext = p[(p["source"] == "paper_ext") & p["filled"].fillna(False)]
    if ext.empty:
        return []
    store = TE.BarStore(day, ext["symbol"].unique(), cfg["bars"]["max_sessions"])
    rng = np.random.default_rng(cfg["simulation"]["seed"])
    model = []
    for _, r in ext.iterrows():
        df = store.bars(r["symbol"])
        pm = np.nan
        if df is not None:
            hist = df[df["date"] <= pd.Timestamp(r["run_date"])]
            if len(hist) >= 60:
                pm = model_p_t1(hist, r["entry"], r["sl"], r["t1"], cfg, rng)
        model.append(pm)
    ext = ext.assign(model_p_t1=model)
    rep = ["", "## External calls (paper-traded, not used for calibration"
           + (")" if not cfg["feedback"]["use_external_outcomes"] else ": used)"), "",
           "| source | trades | real T1 | SL first | avg R net | model P(T1) at their levels |", "|---|---|---|---|---|---|"]
    for src, g in ext.groupby("strategy"):
        rep.append(f"| {src} | {len(g)} | {g['hit_t1'].mean():.1%} | {g['hit_sl'].mean():.1%} | "
                   f"{g['R_net'].astype(float).mean():+.3f} | {g['model_p_t1'].mean():.1%} |")
    return rep


def model_p_t1(hist, entry, sl, t1, cfg, rng, n_paths=2000):
    sim = TE.Simulator(hist, cfg["simulation"], rng, vol_mult=cfg["calib"]["vol_mult"], n_paths=n_paths)
    H = sim.H                                         # paths start at the fill: levels relative to entry
    up = TE.first_hit(np.maximum.accumulate(sim.Hh[:, :H], axis=1), [math.log(t1 / entry)], below=False)[:, 0]
    dn = TE.first_hit(np.minimum.accumulate(sim.L[:, :H], axis=1), [math.log(sl / entry)], below=True)[:, 0]
    raw = float(np.mean(up < dn))                     # same day counts as SL first (conservative)
    return float(TE.platt(np.array([raw]), cfg["calib"]["platt_t1"])[0])


# ============================================================================================ backtest
def universe(cfg, day):
    syms = []
    files = {"top15": "stage1_top15.csv", "fresh": "stage1_fresh.csv", "pool": "stage1_pool.csv"}
    for k in cfg["feedback"]["backtest_universe"]:
        f = TE.ROOT / day / files[k]
        if f.exists():
            syms += pd.read_csv(f)["symbol"].dropna().astype(str).tolist()
    return list(dict.fromkeys(syms))


def _bt_symbol(args):
    sym, df, cfg_path, tcfg_path, seed, mom = args
    cfg = TE.load_cfg(cfg_path)
    import technical_fetch as TF
    tcfg = yaml.safe_load(Path(tcfg_path).read_text(encoding="utf-8"))
    sc, fb = cfg["simulation"], cfg["feedback"]
    W, H = sc["entry_window_days"], sc["horizon_days"]
    rng = np.random.default_rng(seed)
    rows = []
    for i in range(fb["backtest_min_bars"], len(df) - (W + H) + 1, fb["backtest_step"]):
        hist, fut = df.iloc[:i].reset_index(drop=True), df.iloc[i:].reset_index(drop=True)
        try:
            feats = TF.compute_features(hist, tcfg)
            tscore = TF.technical_score(feats, tcfg)[0]
            label = TF.trend_label(feats, tcfg)
        except Exception:                                      # noqa: BLE001 - one bad window must not stop the run
            continue
        row = {"symbol": sym, "technical_score": tscore, "trend_label": label,
               "mom_x": mom.get(pd.Timestamp(hist["date"].iloc[-1]), np.nan) if mom is not None else np.nan,
               "dist_sma200_pct": feats.get("dist_sma200_pct"),
               "avg_traded_value_20d_cr": float((hist["close"] * hist["volume"]).tail(20).mean() / 1e7)}
        try:
            out, _ = TE.plan_stock(row, hist, {}, cfg, rng, n_paths=fb["backtest_paths"])
            rec = {k: out.get(k) for k in PLAN_COLS if k not in ("run_date", "source")}
            rec.update(run_date=out.get("last_bar"), source="backtest")
            res = {c: np.nan for c in OUTCOME_COLS}
            if pd.notna(out.get("entry")):
                res = outcome(rec, fut, cfg)
            else:
                res["fwd_logret"], res["fwd_complete"] = TE.forward(out.get("close", hist["close"].iloc[-1]), fut, H)
        except Exception as e:                                 # noqa: BLE001 - one bad window must not stop the run
            print(f"  skipped {sym} {hist['date'].iloc[-1]:%Y-%m-%d}: {type(e).__name__}: {e}", flush=True)
            continue
        rows.append({**rec, **res})
    return rows


def backtest(cfg, cfg_path, tcfg_path, day, symbols=None, workers=None):
    P = cfg["P"]
    syms = [s.upper() for s in symbols] if symbols else universe(cfg, day)
    if not syms:
        raise SystemExit(f"no Stage-1 files for {day}: run stage1_equation first")
    store = TE.BarStore(day, syms, cfg["bars"]["max_sessions"])
    import momentum_rank as MR                                # the momentum score each stock had on each past date
    mom, regime = MR.history(day, cfg["bars"]["max_sessions"], MR.load_cfg(Path(cfg_path).parent / "momentum.yaml"),
                             with_regime=True)
    jobs = []
    for k, s in enumerate(syms):
        df = store.bars(s)
        if df is not None and len(df) >= cfg["feedback"]["backtest_min_bars"] + 30:
            jobs.append((s, df, str(cfg_path), str(tcfg_path), cfg["simulation"]["seed"] + k, mom.get(s)))
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    rows, t0 = [], datetime.now()
    print(f"backtest: {len(jobs)} stocks, after-T1 mode {cfg['calib']['after_t1_mode']}, min_p_t1 {cfg['calib']['min_p_t1']}",
          flush=True)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        for k, res in enumerate(ex.map(_bt_symbol, jobs), 1):
            rows += res
            if k % 10 == 0 or k == len(jobs):
                print(f"  {k}/{len(jobs)} stocks, {len(rows)} plans, {(datetime.now() - t0).seconds}s", flush=True)
    out = pd.DataFrame(rows)
    if len(out) and "run_date" in out:                       # price regime on each plan date (trade_plan halves size
        mult = (cfg.get("macro") or {}).get("price_regime_mult") or {}   # on Bearish days); for reports and checks
        out["price_regime"] = regime.reindex(pd.to_datetime(out["run_date"])).values
        out["size_mult"] = out["price_regime"].map(mult).fillna(1.0)
    P["backtest"].parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(P["backtest"], index=False)
    print(f"wrote {P['backtest']}: {len(out)} historical plans")


# ============================================================================================ calibrate
def logistic_fit(z, y, w, l2=1e-3):
    X = np.column_stack([np.ones_like(z), z])
    beta = np.array([0.0, 1.0])
    for _ in range(50):
        p = 1 / (1 + np.exp(-X @ beta))
        g = X.T @ (w * (y - p)) - l2 * (beta - [0, 1])
        Hm = (X * (w * p * (1 - p))[:, None]).T @ X + l2 * np.eye(2)
        step = np.linalg.solve(Hm, g)
        beta += step
        if np.abs(step).max() < 1e-8:
            break
    return float(beta[0]), float(beta[1])


def platt_fit(z, y, w, min_sd=0.25, b_bounds=(0.25, 3.0)):
    """Platt (a, b) that is always increasing. If the raw predictions are too narrow to estimate a slope
    (std of logit < min_sd), keep b = 1 and fit only the level a."""
    zm = np.average(z, weights=w)
    if math.sqrt(np.average((z - zm) ** 2, weights=w)) >= min_sd:
        a, b = logistic_fit(z, y, w)
        if b_bounds[0] <= b <= b_bounds[1]:
            return a, b
    a = 0.0
    for _ in range(50):                                        # Newton on a with slope fixed at 1
        p = 1 / (1 + np.exp(-(a + z)))
        g, h = np.sum(w * (y - p)), np.sum(w * p * (1 - p)) + 1e-9
        a += g / h
        if abs(g / h) < 1e-9:
            break
    return float(a), 1.0


def boolcol(s):
    return s.fillna(False).astype(str).str.lower().isin(["true", "1", "1.0"])


def load_samples(cfg):
    P, fb, sc = cfg["P"], cfg["feedback"], cfg["simulation"]
    parts = []
    if P["outcomes"].exists():
        live = pd.read_csv(P["outcomes"])
        live["w"] = fb["live_weight"]
        parts.append(live)
    if fb.get("use_external_outcomes"):
        p = read_paper(cfg)
        if p is not None:
            ext = p[(p["source"] == "paper_ext") & (p["status"] == "CLOSED")].copy()
            if len(ext):
                ext["t1_known"], ext["complete"], ext["w"] = True, True, fb["live_weight"]
                parts.append(ext)
    if P["backtest"].exists():
        bt = pd.read_csv(P["backtest"])
        bt["w"] = min(1.0, fb["backtest_step"] / sc["horizon_days"])
        parts.append(bt)
    if not parts:
        return None
    d = pd.concat(parts, ignore_index=True)
    for c in ("filled", "hit_t1", "hit_sl", "hit_t2", "t1_known", "complete", "fwd_complete"):
        d[c] = boolcol(d[c]) if c in d else False
    d["vol_mult"] = d.get("vol_mult", pd.Series(1.0, index=d.index)).fillna(1.0)
    return d


def tune_min_p_t1(current, rate, n, fb):
    """Move min_p_t1 in small steps so the REAL T1 hit rate converges to the target (bounded)."""
    lo, hi = fb["min_p_t1_bounds"]
    if n < fb["tune_min_samples"] or rate is None:
        return current
    if rate < fb["target_t1_rate"] - fb["tune_tolerance"]:
        current += fb["tune_step_up"]
    elif rate > fb["target_t1_rate"] + 0.05:
        current -= fb["tune_step_down"]
    return round(float(min(hi, max(lo, current))), 2)


def calibrate(cfg, day=None):
    P, fb, sc, m, a1 = cfg["P"], cfg["feedback"], cfg["simulation"], cfg["model"], cfg["after_t1"]
    H = sc["horizon_days"]
    d = load_samples(cfg)
    if d is None:
        print("calibrate: no outcomes or backtest yet (run `seed` once)")
        return
    old, prior, feats = cfg["calib"], m["drift_coef_prior"], TE.FEATURES
    rep = [f"# Trade-plan feedback report ({datetime.now():%Y-%m-%d %H:%M})", ""]

    # 1. volatility multiplier
    fw = d[d["fwd_complete"] & d["sigma_used"].notna() & (d["sigma_used"] > 0)].copy()
    sig_base = fw["sigma_used"] / fw["vol_mult"]
    z = fw["fwd_logret"] / (sig_base * math.sqrt(H))
    n_eff = fw["w"].sum()
    raw_mult = float(np.sqrt(np.average(z ** 2, weights=fw["w"]))) if len(fw) else 1.0
    vol_mult = float(np.clip(1 + n_eff / (n_eff + fb["vol_shrink"]) * (raw_mult - 1), *fb["vol_mult_bounds"]))

    # 2. drift coefficients (ridge toward the prior, de-meaned per date)
    fw["y"] = fw["fwd_logret"] / (sig_base * vol_mult * H)
    X = fw[[f"x_{k}" for k in feats]].fillna(0.0)
    grp, wts = fw["run_date"], fw["w"]

    def demean(s):
        return s - (s * wts).groupby(grp).transform("sum") / wts.groupby(grp).transform("sum")

    Xd, yd, wv = X.apply(demean).values, demean(fw["y"]).values, wts.values
    b0 = np.array([prior[k] for k in feats])
    free = np.array([k not in (m.get("drift_locked") or []) for k in feats])     # locked ones stay at the prior
    yd = yd - Xd[:, ~free] @ b0[~free]
    var = (Xd ** 2 * wv[:, None]).sum(0) / max(wv.sum(), 1e-9)
    lam = np.where(var > 1e-9, fb["prior_strength"] * var, 1.0)
    Xf, lf, beta = Xd[:, free], lam[free], b0.copy()
    beta[free] = np.clip(np.linalg.solve((Xf * wv[:, None]).T @ Xf + np.diag(lf),
                                         (Xf * wv[:, None]).T @ yd + lf * b0[free]), *fb["coef_bounds"])
    drift_coef = {k: round(float(v), 5) for k, v in zip(feats, beta)}

    # 3. Platt calibration
    t1 = d[d["filled"] & d["t1_known"] & d["p_t1_raw"].notna()]

    def fit(col, target):
        if len(t1) < 30:
            return {"a": 0.0, "b": 1.0}, None
        p = np.clip(t1[col].values, 1e-4, 1 - 1e-4)
        af, bf = platt_fit(np.log(p / (1 - p)), t1[target].astype(float).values, t1["w"].values)
        al = t1["w"].sum() / (t1["w"].sum() + fb["platt_shrink"])
        return {"a": round(float(al * af), 4), "b": round(float(1 + al * (bf - 1)), 4)}, (round(af, 3), round(bf, 3))

    platt_t1, fit_t1 = fit("p_t1_raw", "hit_t1")
    platt_sl, fit_sl = fit("p_sl_raw", "hit_sl")

    # 3b. Platt per market regime (only rows that carry a regime: journal / paper, not backtest),
    #     shrunk toward the global fit so a regime with few trades stays close to it
    by_regime = {}
    if "regime" in t1:
        for reg, g in t1[t1["regime"].notna()].groupby("regime"):
            if len(g) < fb["regime_min_samples"]:
                continue
            p = np.clip(g["p_t1_raw"].values, 1e-4, 1 - 1e-4)
            af, bf = platt_fit(np.log(p / (1 - p)), g["hit_t1"].astype(float).values, g["w"].values)
            al = g["w"].sum() / (g["w"].sum() + fb["regime_shrink"])
            by_regime[str(reg)] = {"a": round(float(platt_t1["a"] + al * (af - platt_t1["a"])), 4),
                                   "b": round(float(platt_t1["b"] + al * (bf - platt_t1["b"])), 4), "n": int(len(g))}

    # 4. min_p_t1: nudge toward a REAL T1 hit rate of target_t1_rate (plans the agent would act on)
    act = t1[t1["action"].astype(str).str.startswith("BUY")] if "action" in t1 else t1
    th_rate = float(np.average(act["hit_t1"], weights=act["w"])) if len(act) else None
    th_n = len(act)
    edge_mode = cfg["levels"].get("selection", "p_t1") == "edge"
    # edge mode: P(T1) is no longer a filter (targets are >= 1R), so there is no hit rate to steer toward
    min_p_t1 = old["min_p_t1"] if edge_mode else tune_min_p_t1(old["min_p_t1"], th_rate, th_n, fb)

    # 5. after-T1 stop rule
    cols = [f"R_net_{k}" for k in TE.MODES]
    comp = d[d["filled"] & d["complete"]].dropna(subset=[c for c in cols if c in d])
    mode_R = {k: float(np.average(comp[f"R_net_{k}"], weights=comp["w"])) if len(comp) and f"R_net_{k}" in comp else None
              for k in TE.MODES}
    mode = a1["default"] if a1["mode"] == "auto" else a1["mode"]
    if a1["mode"] == "auto" and len(comp) >= a1["min_samples"] and all(v is not None for v in mode_R.values()):
        best = max(mode_R, key=mode_R.get)
        if mode_R[best] - mode_R[a1["default"]] >= a1["min_edge_R"]:
            mode = best

    version = datetime.now().strftime("%Y%m%d-%H%M")
    calib = {"version": version, "updated": datetime.now().isoformat(timespec="seconds"),
             "samples": {"live_plans": int((d["source"] == "live").sum()),
                         "backtest_plans": int((d["source"] == "backtest").sum()),
                         "forward_returns": int(len(fw)), "t1_outcomes": int(len(t1)), "completed_trades": int(len(comp))},
             "drift_coef": drift_coef, "vol_mult": round(vol_mult, 4), "platt_t1": platt_t1, "platt_sl": platt_sl,
             "platt_t1_by_regime": by_regime,
             "min_p_t1": round(float(min_p_t1), 2), "after_t1_mode": mode,
             "after_t1_avg_R": {k: (round(v, 4) if v is not None else None) for k, v in mode_R.items()}}
    P["calibration"].parent.mkdir(parents=True, exist_ok=True)
    P["calibration"].write_text("# written by trade_feedback.py calibrate - delete to fall back to the priors\n"
                                + yaml.safe_dump(calib, sort_keys=False), encoding="utf-8")

    # ---- report
    rep += [f"Samples: {calib['samples']}", "", "## T1 success (filled plans with a known result)", ""]
    for src, g in t1.groupby("source"):
        pc = TE.platt(g["p_t1_raw"].values, platt_t1)
        dt1 = g.loc[g["hit_t1"], "days_to_t1"] if "days_to_t1" in g else pd.Series(dtype=float)
        rep.append(f"- **{src}**: {len(g)} plans | T1 hit **{g['hit_t1'].mean():.1%}** | SL first {g['hit_sl'].mean():.1%} | "
                   f"predicted P(T1) {pc.mean():.1%} | T2 hit {g['hit_t2'].mean():.1%} | avg R net {g['R_net'].mean():+.3f} | "
                   f"days to T1: median {dt1.median():.0f}, predicted {g['exp_days_t1'].median():.0f}")
    act_all = t1[t1["action"].astype(str).str.startswith("BUY")] if "action" in t1 else t1.iloc[:0]
    if len(act_all):
        rep.append(f"- **actionable only (BUY_*)**: {len(act_all)} plans | T1 hit **{act_all['hit_t1'].mean():.1%}** | "
                   f"SL first {act_all['hit_sl'].mean():.1%} | T2 hit {act_all['hit_t2'].mean():.1%} | "
                   f"avg R net **{act_all['R_net'].mean():+.3f}**")
    if len(t1):
        rep += ["", "| predicted P(T1) | plans | realised T1 | SL first | avg R net | median days to T1 |",
                "|---|---|---|---|---|---|"]
        pcall = pd.Series(TE.platt(t1["p_t1_raw"].values, platt_t1), index=t1.index)
        for k, g in t1.groupby(pd.cut(pcall, [0, .6, .65, .7, .75, .8, .85, 1.0]), observed=True):
            rep.append(f"| {k} | {len(g)} | {g['hit_t1'].mean():.1%} | {g['hit_sl'].mean():.1%} | "
                       f"{g['R_net'].mean():+.3f} | {g.loc[g['hit_t1'], 'days_to_t1'].median():.0f} |")
    reg_rows = t1[t1["regime"].notna()] if "regime" in t1 else t1.iloc[:0]
    if len(reg_rows):
        rep += ["", "## T1 by market condition (journal + paper plans)", "",
                "| group | plans | predicted P(T1) | realised T1 | avg R net | Platt used |", "|---|---|---|---|---|---|"]
        pc_g = pd.Series(TE.platt(reg_rows["p_t1_raw"].values, platt_t1), index=reg_rows.index)
        for reg, g in reg_rows.groupby("regime"):
            ab = by_regime.get(str(reg))
            rep.append(f"| regime {reg} | {len(g)} | {pc_g[g.index].mean():.1%} | {g['hit_t1'].mean():.1%} | "
                       f"{g['R_net'].astype(float).mean():+.3f} | {'own (n=' + str(ab['n']) + ')' if ab else 'global'} |")
        if "M" in reg_rows:
            for band, g in reg_rows.groupby(pd.cut(reg_rows["M"].astype(float), [0, 40, 50, 60, 100]), observed=True):
                rep.append(f"| M {band} | {len(g)} | {pc_g[g.index].mean():.1%} | {g['hit_t1'].mean():.1%} | "
                           f"{g['R_net'].astype(float).mean():+.3f} | – |")
    if edge_mode:
        rep += ["", "## Edge over break-even (selection: edge)", "",
                "A plan's edge = calibrated P(T1) - the P(T1) it needs to break even at its T1/SL distances. "
                "If the edge is real, realised T1 beats `needs` and avg R net is above 0.", ""]
        e = t1[t1["edge_p_t1"].notna()] if "edge_p_t1" in t1 else t1.iloc[:0]
        if len(e):
            rep += ["| predicted edge | plans | needs | predicted P(T1) | realised T1 | avg R net |", "|---|---|---|---|---|---|"]
            pc_e = pd.Series(TE.platt(e["p_t1_raw"].values, platt_t1), index=e.index)
            for k, g in e.groupby(pd.cut(e["edge_p_t1"].astype(float), [-1, 0, .03, .06, .10, 1]), observed=True):
                rep.append(f"| {k} | {len(g)} | {g['be_p_t1'].astype(float).mean():.1%} | {pc_e[g.index].mean():.1%} | "
                           f"{g['hit_t1'].mean():.1%} | {g['R_net'].astype(float).mean():+.3f} |")
        else:
            rep.append("No plans with an edge column yet (they appear after the next backtest).")
    else:
        rep += ["", f"## min_p_t1 (target: real T1 hits >= {fb['target_t1_rate']:.0%})", "",
                f"previous {old['min_p_t1']} -> new **{calib['min_p_t1']}**"
                + (f" (actionable plans hit T1 {th_rate:.1%} of the time, n={th_n})" if th_rate is not None else
                   " (not enough samples yet)")]
    rep += ["", "## After-T1 stop rule (same plans replayed with each rule; avg R net per filled trade)", "",
            "| rule | avg R net | exits |", "|---|---|---|"]
    for k in TE.MODES:
        ex = comp[f"exit_{k}"].value_counts(normalize=True).head(4) if f"exit_{k}" in comp else pd.Series(dtype=float)
        rep.append(f"| {k}{' (chosen)' if k == mode else ''} | "
                   f"{'n/a' if mode_R[k] is None else f'{mode_R[k]:+.3f}'} | "
                   + ", ".join(f"{i} {v:.0%}" for i, v in ex.items()) + " |")
    rep += ["", "## Drift coefficients", "", "| feature | prior | previous | new |", "|---|---|---|---|"]
    for k in feats:
        rep.append(f"| {k} | {prior[k]:+.4f} | {old['drift_coef'].get(k, prior[k]):+.4f} | {drift_coef[k]:+.4f}"
                   f"{' (locked)' if k in (m.get('drift_locked') or []) else ''} |")
    rep += ["", f"Volatility multiplier: previous {old['vol_mult']:.3f} -> realised/simulated {raw_mult:.3f} -> new {vol_mult:.3f}",
            f"Platt P(T1): fitted {fit_t1} -> used {platt_t1};  Platt P(SL): fitted {fit_sl} -> used {platt_sl}",
            "", "Backtest rows have no fundamental / news / red-flag history; those coefficients move only with live outcomes."]
    if day:
        try:
            rep += external_report(cfg, day)
        except Exception as e:                              # noqa: BLE001 - the report must not stop calibration
            rep += ["", f"External calls: not scored ({type(e).__name__}: {e})"]
    P["report"].write_text("\n".join(rep) + "\n", encoding="utf-8")
    print("\n".join(rep))
    print(f"\nwrote {P['calibration']} (version {version})")


# ============================================================================================ main
def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["resolve", "backtest", "calibrate", "daily", "seed"])
    ap.add_argument("--config", required=True)
    ap.add_argument("--technical-config", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--symbols", nargs="*")
    ap.add_argument("--workers", type=int)
    a = ap.parse_args()
    cfg = TE.load_cfg(a.config)
    if a.command in ("resolve", "daily"):
        resolve(cfg, a.date)
    if a.command in ("backtest", "seed"):
        backtest(cfg, a.config, a.technical_config, a.date, a.symbols, a.workers)
    if a.command in ("calibrate", "daily", "seed"):
        calibrate(TE.load_cfg(a.config), a.date)
    if a.command == "seed":
        print("\n--- seed pass 2: backtest again with the learned values, then refit ---", flush=True)
        backtest(TE.load_cfg(a.config), a.config, a.technical_config, a.date, a.symbols, a.workers)
        calibrate(TE.load_cfg(a.config), a.date)


if __name__ == "__main__":
    main()
