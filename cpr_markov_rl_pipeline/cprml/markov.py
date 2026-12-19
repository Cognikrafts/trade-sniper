"""Markov probability layer (FR-MKV-01..07).

State of a decision (FR-MKV-01): last close's position vs its CPR (above / inside / below) x the current CPR's width
(narrow / other): 6 states. Tables are kept per state and per regime (FR-MKV-02).

Hit-rate tables (FR-MKV-05): P(T1 first), P(SL first), P(time exit), P(T2 before SL), from simulated TC trades.
- Only trades whose exit session is before the decision session count (FR-MKV-07).
- Counts decay with a half-life in sessions (FR-MKV-03): a trade closed at session e weighs 2^((e - D)/h) at D.
- Smoothing prior (FR-MKV-04): a cell's rate is pulled toward its parent with prior_strength pseudo-trades
  (stock cell -> pooled cell -> all trades).
- R:R band (markov.rr_band_edges): the target's distance changes how often it is hit, so every level of the
  hierarchy is also split by the trade's R:R to T1 (stock|cell|band -> cell|band -> band). Empty edges = no split.
- Pooling (FR-MKV-06): the stock's own cell is used only when its effective count reaches min_obs.
Everything is computed with cumulative sums by exit session, so each decision sees exactly the closed history.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

OUTCOMES = ["o_t1", "o_sl", "o_time", "o_t2"]          # o_ prefix: candidates already have t1/sl/t2 price columns
GROSS = ["Rg_sl", "Rg_time", "cost_R"]


def state(pos, width_class) -> pd.Series:
    p = pd.Series(pos, dtype=object)
    w = np.where(pd.Series(width_class).eq("narrow"), "narrow", "other")
    out = p + "|" + w
    out[p.isna() | pd.Series(width_class).isna()] = None
    return out


def attach(cand: pd.DataFrame, reg: pd.DataFrame) -> pd.DataFrame:
    """Add the decision state and the previous period's filtered regime to candidates."""
    r = reg.sort_values(["symbol", "period"])
    g = r.groupby("symbol", sort=False)
    prev = pd.DataFrame({"symbol": r["symbol"], "period": g["period"].shift(-1),
                         "prev_regime": r["regime"], "prev_p_up": r["p_up"], "prev_p_down": r["p_down"]}).dropna(subset=["period"])
    out = cand.merge(prev, on=["symbol", "period"], how="left")
    out["state"] = state(out["prev_pos"], out["width_class"]).values
    out["cell"] = np.where(out["state"].notna() & out["prev_regime"].notna(),
                           out["state"].astype(str) + "|" + out["prev_regime"].astype(str), None)
    return out


def rr_band(rr, edges) -> np.ndarray:
    """Band label of each R:R to T1 from fixed edges, e.g. [1.7, 2.0, 2.5] -> 'rr<1.7', 'rr1.7-2', 'rr2-2.5', 'rr>=2.5'."""
    rr = np.asarray(rr, float)
    if not edges:
        return np.full(len(rr), "rr_all", dtype=object)
    e = [float(x) for x in edges]
    fmt = lambda x: f"{x:g}"  # noqa: E731
    labels = [f"rr<{fmt(e[0])}"] + [f"rr{fmt(a)}-{fmt(b)}" for a, b in zip(e[:-1], e[1:])] + [f"rr>={fmt(e[-1])}"]
    out = np.array(labels, dtype=object)[np.searchsorted(e, rr, side="right")]
    out[np.isnan(rr)] = None
    return out


def _outcomes(t: pd.DataFrame) -> pd.DataFrame:
    er = t["exit_reason"]
    sl = er.eq("sl")
    tm = ~sl & ~er.eq("t1")
    return pd.DataFrame({"n": 1.0, "o_t1": er.eq("t1").astype(float), "o_sl": sl.astype(float),
                         "o_time": tm.astype(float), "o_t2": t["reach_t2"].astype(float),
                         "Rg_sl": np.where(sl, t["R_gross"], 0.0), "Rg_time": np.where(tm, t["R_gross"], 0.0),
                         "cost_R": (t["R_gross"] - t["R_net"]).values}, index=t.index)


def _cum(closed: pd.DataFrame, key: str, h: float) -> pd.DataFrame:
    c = closed.sort_values("exit_sess", kind="stable")
    w = np.exp2(c["exit_sess"].values / h)
    cols = ["n"] + OUTCOMES + GROSS
    vals = c[cols].to_numpy(float) * w[:, None]
    cs = pd.DataFrame(vals, columns=cols, index=c.index).groupby(c[key].values).cumsum()
    cs[key] = c[key].values
    cs["exit_sess"] = c["exit_sess"].values
    return cs.sort_values("exit_sess", kind="stable")


def _query(q: pd.DataFrame, cs: pd.DataFrame, key: str | None, h: float) -> pd.DataFrame:
    """Decayed sums of trades closed strictly before each query's session."""
    cols = ["n"] + OUTCOMES + GROSS
    left = q[["sess"] + ([key] if key else [])].copy()
    left["_i"] = np.arange(len(left))
    left = left.sort_values("sess", kind="stable")
    kw = {"by": key} if key else {}
    m = pd.merge_asof(left, cs[cols + ["exit_sess"] + ([key] if key else [])], left_on="sess", right_on="exit_sess",
                      direction="backward", allow_exact_matches=False, **kw)
    m = m.sort_values("_i")
    scale = np.exp2(-m["sess"].values / h)
    return pd.DataFrame(m[cols].fillna(0).to_numpy() * scale[:, None], columns=cols, index=q.index)


def hit_rates(cand: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    """For every candidate row: p_t1, p_sl, p_time, p_t2, expected R after costs (FR-RANK-01), the effective count
    and whether the stock's own cell or the pooled one was used."""
    mk = cfg["markov"]
    h, a = mk["half_life_sessions"], mk["prior_strength"]
    tc = cand["entry_type"].eq("tc")
    edges = mk.get("rr_band_edges") or []

    def keys(t):
        t["all"] = rr_band(t["rr_t1"].values, edges)
        t["pcell"] = t["cell"] + "|" + t["all"]
        t["scell"] = t["symbol"] + "|" + t["pcell"]
        return t

    ok = tc & cand["cell"].notna() & cand["rr_t1"].notna()
    closed = cand[ok & cand["traded"]].copy()
    closed["exit_sess"] = closed["sess"] + closed["exit_bar"]
    closed = keys(pd.concat([closed, _outcomes(closed)], axis=1))
    q = keys(cand[ok][["sess", "symbol", "cell", "rr_t1"]].copy())
    G = _query(q, _cum(closed, "all", h), "all", h)
    P = _query(q, _cum(closed, "pcell", h), "pcell", h)
    S = _query(q, _cum(closed, "scell", h), "scell", h)
    out = pd.DataFrame({"rr_band": q["all"].values}, index=q.index)
    rates = {}
    for k in OUTCOMES + GROSS:
        g = G[k] / G["n"].where(G["n"] > 0)                           # no history yet -> NaN
        p = (P[k] + a * g) / (P["n"] + a)
        s = (S[k] + a * p) / (S["n"] + a)
        rates[k] = np.where(S["n"] >= mk["min_obs"], s, p)
    tot = rates["o_t1"] + rates["o_sl"] + rates["o_time"]
    for k in ("t1", "sl", "time"):
        out[f"p_{k}"] = rates[f"o_{k}"] / tot
    out["p_t2"] = rates["o_t2"]
    # conditional gross R of SL and time exits, per unit probability
    with np.errstate(divide="ignore", invalid="ignore"):
        rsl = np.where(rates["o_sl"] > 0, rates["Rg_sl"] / rates["o_sl"], -1.0)
        rtm = np.where(rates["o_time"] > 0, rates["Rg_time"] / rates["o_time"], 0.0)
    out["ev_R"] = out["p_t1"] * q["rr_t1"] + out["p_sl"] * rsl + out["p_time"] * rtm - rates["cost_R"]
    out["n_eff_pool"] = P["n"].values
    out["n_eff_stock"] = S["n"].values
    out["stock_table"] = S["n"].values >= mk["min_obs"]
    return out


def transitions(feats: pd.DataFrame, reg: pd.DataFrame, start, end, prior: float = 1.0) -> pd.DataFrame:
    """Transition matrix per regime (FR-MKV-02) from period p-1's state to period p's, over periods in [start, end]
    (undecayed; for reporting). Rows: regime | from-state; columns: to-state."""
    per = feats.drop_duplicates(["symbol", "period"])[["symbol", "period", "prev_pos", "width_class"]].copy()
    per = per.sort_values(["symbol", "period"])
    per["s"] = state(per["prev_pos"].values, per["width_class"].values).values
    g = per.groupby("symbol", sort=False)
    per["s_next"] = g["s"].shift(-1)
    per = per.merge(reg[["symbol", "period", "regime"]], on=["symbol", "period"], how="left")
    per = per[(per["period"] >= start) & (per["period"] <= end)].dropna(subset=["s", "s_next", "regime"])
    ct = pd.crosstab([per["regime"], per["s"]], per["s_next"]) + prior
    return ct.div(ct.sum(1), axis=0)
