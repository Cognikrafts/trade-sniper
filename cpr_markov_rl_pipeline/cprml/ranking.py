"""CPR as a stock-ranking signal: does CPR state pick better stocks to hold for a month than momentum or chance?

Each month, on its first session D, every tradable index member is scored from data up to D-1's close, the top N
(sector cap from config) are bought at D's open and held to the next month's first open. Return is measured
against the equal-weight universe (all tradable members, same dates), so market direction cancels out.

Models (fixed hypotheses, not tuned):
  mom   12-1 month momentum only (the well-known benchmark)
  cpr   monthly + weekly CPR state only
  all   CPR + momentum + volatility / 52-week-high features
Weights: pooled least squares of the cross-sectional rank of next-month excess return on cross-sectional feature
ranks, fitted on the fold's train years only; the validation year is reported, the test year is run once.
Y10 is not read.
"""
from __future__ import annotations

import logging

import numpy as np
import pandas as pd

from . import backtest as B
from . import config as C
from . import costs
from . import validate as V

log = logging.getLogger(__name__)

CPR_M = ["m_pos", "m_rel", "m_width_rank", "m_dist_tc", "m_virgin_above", "m_virgin_below"]
CPR_W = ["w_pos", "w_rel", "w_width_rank", "w_dist_tc"]
MOM = ["mom_12_1"]
OTHER = ["mom_6", "mom_3", "rev_1", "vol_63", "off_high"]
MODELS = {"mom": MOM, "cpr": CPR_M + CPR_W, "all": CPR_M + CPR_W + MOM + OTHER}


def _cpr_cols(f: pd.DataFrame, p: str) -> pd.DataFrame:
    return pd.DataFrame({
        "symbol": f["symbol"].values, "date": f["date"].values,
        f"{p}_pos": f["prev_pos"].map({"above": 1.0, "inside": 0.0, "below": -1.0}).values,
        f"{p}_rel": f["relation"].map({"higher": 1.0, "lower": -1.0}).fillna(0.0).where(f["relation"].notna()).values,
        f"{p}_width_rank": f["width_rank"].values,
        f"{p}_dist_tc": ((f["prev_close"] - f["tc"]) / f["atr"]).values,
        f"{p}_virgin_above": f["virgin_above_pct"].values, f"{p}_virgin_below": f["virgin_below_pct"].values})


def panel(cfg_m: dict, cfg_w: dict) -> pd.DataFrame:
    """One row per (month start D, tradable member): features known before D's open and the next-month return."""
    fm = B.features(cfg_m).sort_values(["symbol", "sess"]).reset_index(drop=True)
    fw = B.features(cfg_w)[["symbol", "date", "prev_pos", "relation", "width_rank", "prev_close", "tc", "atr",
                            "virgin_above_pct", "virgin_below_pct"]]
    g = fm.groupby("symbol", sort=False)
    c1 = g["adj_close"].shift(1)                                   # D-1 close
    lag = lambda n: g["adj_close"].shift(n)                        # noqa: E731
    fm["mom_12_1"] = lag(22) / lag(253) - 1
    fm["mom_6"] = c1 / lag(127) - 1
    fm["mom_3"] = c1 / lag(64) - 1
    fm["rev_1"] = c1 / lag(22) - 1
    fm["vol_63"] = g["ret"].transform(lambda s: s.shift(1).rolling(63, min_periods=40).std())
    fm["off_high"] = c1 / g["adj_high"].transform(lambda s: s.shift(1).rolling(252, min_periods=120).max()) - 1
    # next-month return: D's open to the next decision session's open (last close if the stock stops trading)
    dec = B.decision_day(fm, cfg_m)
    dd = np.sort(fm.loc[dec, "date"].unique())
    nxt = pd.Series(np.append(dd[1:], np.datetime64("NaT")), index=dd)
    fm["next_dec"] = fm["date"].map(nxt)
    px = fm[["symbol", "date", "adj_open", "adj_close"]].sort_values("date")
    rows = fm[dec & fm["tradable"]].copy()
    ex = rows[["symbol", "next_dec"]].dropna().sort_values("next_dec")
    # price at the next decision: that day's open if it trades, else the last close before it
    on = ex.merge(px[["symbol", "date", "adj_open"]], left_on=["symbol", "next_dec"], right_on=["symbol", "date"],
                  how="left")
    last = pd.merge_asof(ex.reset_index(), px[["symbol", "date", "adj_close"]].rename(columns={"date": "d2"}),
                         left_on="next_dec", right_on="d2", by="symbol", allow_exact_matches=False,
                         direction="backward").set_index("index")
    exit_px = pd.Series(np.where(on["adj_open"].notna().values, on["adj_open"].values,
                                 last.loc[ex.index, "adj_close"].values), index=ex.index)
    rows["fwd"] = exit_px.reindex(rows.index) / rows["adj_open"] - 1
    m = _cpr_cols(rows, "m")
    for c in m.columns[2:]:
        rows[c] = m[c].values
    rows = rows.merge(_cpr_cols(fw, "w"), on=["symbol", "date"], how="left")
    rows["excess"] = rows["fwd"] - rows.groupby("date")["fwd"].transform("mean")
    keep = ["date", "symbol", "sector", "sess", "turnover_cr", "fwd", "excess"] + MODELS["all"]
    return rows[keep].dropna(subset=["fwd"]).reset_index(drop=True)


def _ranks(p: pd.DataFrame, cols: list[str]) -> pd.DataFrame:
    """Cross-sectional percentile rank in [-0.5, 0.5]; missing = 0 (the middle)."""
    r = p.groupby("date")[cols].rank(pct=True) - 0.5
    return r.fillna(0.0)


def ic_table(p: pd.DataFrame, years: list[int], cfg: dict) -> pd.DataFrame:
    """Mean monthly Spearman IC of each feature with next-month excess return, and its t-stat across months."""
    q = p[C.year_of(cfg, p["date"]).isin(years).values]
    R = _ranks(q, MODELS["all"] + ["excess"])
    R["date"] = q["date"].values
    ic = R.groupby("date").apply(lambda d: d[MODELS["all"]].corrwith(d["excess"]))
    return pd.DataFrame({"mean_IC": ic.mean(), "t_stat": ic.mean() / ic.std() * np.sqrt(ic.count()),
                         "months_positive": (ic > 0).mean()}).reset_index(names="feature")


def fit(p: pd.DataFrame, cols: list[str], ridge: float = 1.0) -> np.ndarray:
    X = _ranks(p, cols).to_numpy()
    y = (p.groupby("date")["excess"].rank(pct=True) - 0.5).to_numpy()
    return np.linalg.solve(X.T @ X + ridge * np.eye(len(cols)), X.T @ y)


def portfolio(p: pd.DataFrame, score: np.ndarray, cfg: dict, n: int) -> pd.DataFrame:
    """Monthly top-n (sector cap) equal weight; costs on names bought and sold. Returns one row per month."""
    q = p.assign(score=score).sort_values(["date", "score", "symbol"], ascending=[True, False, True])
    q = q[q.groupby(["date", "sector"]).cumcount() < cfg["ranking"]["max_per_sector"]]
    q = q[q.groupby("date").cumcount() < n]
    cap = cfg["sizing"]["capital"]
    leg = float(costs.trade_cost(cap / n, cap / n, cfg, "delivery")) / 2 / (cap / n)   # cost per leg, share of value
    uni = p.groupby("date")["fwd"].mean()
    out, prev = [], set()
    for d, g in q.groupby("date"):
        cur = set(g["symbol"])
        trades = len(cur - prev) + len(prev - cur)
        gross = g["fwd"].mean()
        out.append({"date": d, "gross": gross, "cost": trades * leg / n, "net": gross - trades * leg / n,
                    "universe": uni[d], "names": len(cur), "turnover": trades / (2 * n)})
        prev = cur
    r = pd.DataFrame(out)
    r["excess_net"] = r["net"] - r["universe"]
    return r


def random_pct(p: pd.DataFrame, port: pd.DataFrame, n: int, runs: int, seed: int, leg: float) -> float:
    """Percentile of the portfolio's compounded net return among random n-stock portfolios from the same universe
    (full turnover costs for the random ones too)."""
    rng = np.random.default_rng(seed)
    tot = np.ones(runs)
    for d, g in p[p["date"].isin(port["date"])].groupby("date"):
        f = g["fwd"].to_numpy()
        k = min(n, len(f))
        pick = np.argsort(rng.random((runs, len(f))), axis=1)[:, :k]
        tot *= 1 + f[pick].mean(1) - 2 * leg
    return 100 * float((tot < np.prod(1 + port["net"].values)).mean())


def run(cfg_m: dict, cfg_w: dict, n: int = 20) -> dict:
    p = panel(cfg_m, cfg_w)
    p = p[V.period_mask(cfg_m, p["date"], list(range(1, cfg_m["years"]["count"])))].reset_index(drop=True)
    yr = C.year_of(cfg_m, p["date"]).values
    cap = cfg_m["sizing"]["capital"]
    leg = float(costs.trade_cost(cap / n, cap / n, cfg_m, "delivery")) / 2 / (cap / n)
    ics, rows, months, weights = [], [], [], []
    for f in C.folds(cfg_m):
        tr = np.isin(yr, f["train"])
        ic = ic_table(p, f["train"], cfg_m).assign(fold=f["name"])
        ics.append(ic)
        for name, cols in MODELS.items():
            w = fit(p[tr], cols)
            weights.append({"fold": f["name"], "model": name, **dict(zip(cols, np.round(w, 4)))})
            for part, y in (("validate", f["validate"]), ("test", f["test"])):
                q = p[yr == y]
                sc = _ranks(q, cols).to_numpy() @ w
                port = portfolio(q, sc, cfg_m, n)
                dec = q.assign(s=sc).groupby("date")["s"].rank(pct=True)
                top = q[dec >= 0.9].groupby("date")["excess"].mean()
                rows.append({"fold": f["name"], "model": name, "part": part, "year": f"Y{y}",
                             "months": len(port), "net %": 100 * (np.prod(1 + port["net"]) - 1),
                             "universe %": 100 * (np.prod(1 + port["universe"]) - 1),
                             "excess net %/month": 100 * port["excess_net"].mean(),
                             "months beating universe": (port["excess_net"] > 0).mean(),
                             "top decile excess %/month (gross)": 100 * top.mean(),
                             "turnover": port["turnover"].mean(),
                             "pct vs random": random_pct(q, port, n, 1000, cfg_m["validation"]["seed"] + y, leg)})
                if part == "test":
                    months.append(port.assign(model=name, fold=f["name"]))
    return {"ic": pd.concat(ics), "results": pd.DataFrame(rows), "months": pd.concat(months),
            "weights": pd.DataFrame(weights), "leg_cost": leg, "panel_rows": len(p)}
