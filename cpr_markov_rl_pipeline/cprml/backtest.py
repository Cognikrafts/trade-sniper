"""Backtest engine (FR-BT-04/05, FR-RANK-03/04).

1. features(): panel + CPR + ATR, cached.
2. candidates(): for every tradable stock-day and entry type, the levels and the simulated outcome after costs.
   Since every variant trades the same rules, variants only differ in which candidates they pick, so the
   candidate table is built once and every selection (Variant A, random entries, later B/C/D) is fast.
3. select(): the daily portfolio, top N by score with a per-sector cap.
4. daily_returns() / metrics().
Returns are on a fixed capital base (no compounding inside a day); equity curves compound the daily returns.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re

import numpy as np
import pandas as pd

from . import config as C
from . import costs, cpr, data, levels, sim

log = logging.getLogger(__name__)


def _key(cfg: dict, parts: list[str]) -> str:
    return hashlib.sha256(json.dumps({p: cfg[p] for p in parts}, sort_keys=True).encode()).hexdigest()[:10]


def features(cfg: dict, refresh: bool = False) -> pd.DataFrame:
    out = C.path(cfg, "model_dir") / f"features_{_key(cfg, ['cpr', 'data'])}_{cfg['levels']['atr_period']}.parquet"
    if out.exists() and not refresh:
        return pd.read_parquet(out)
    df = data.panel(cfg, refresh)
    df = cpr.features(df, cfg)
    df["atr"] = cpr.atr(df, cfg["levels"]["atr_period"])
    df.to_parquet(out, index=False)
    return df


def forward_bars(df: pd.DataFrame, hold: int) -> tuple[np.ndarray, ...]:
    """(n, hold) adjusted O/H/L/C from each row's own bar on, within the symbol and over consecutive sessions."""
    g = df.groupby("symbol", sort=False)
    mats = []
    for col in ("adj_open", "adj_high", "adj_low", "adj_close"):
        m = np.full((len(df), hold), np.nan)
        for k in range(hold):
            v = g[col].shift(-k).values if k else df[col].values
            ok = (g["sess"].shift(-k).values - df["sess"].values) == k if k else np.ones(len(df), bool)
            m[:, k] = np.where(ok, v, np.nan)
        mats.append(m)
    return tuple(mats)


CAND_COLS = ["date", "period", "symbol", "sector", "sess", "adj_factor", "tc", "bc", "pivot", "r1", "r2", "width_pct",
             "width_rank", "width_class", "relation", "prev_pos", "prev_virgin", "virgin_above_pct",
             "virgin_below_pct", "atr", "prev_close", "turnover_cr"]


def candidates(cfg: dict, feats: pd.DataFrame | None = None, refresh: bool = False) -> pd.DataFrame:
    """One row per tradable stock-day x entry type with valid levels, with the simulated outcome."""
    key = _key(cfg, ["cpr", "data", "levels", "sizing", "costs"])
    out = C.path(cfg, "model_dir") / f"candidates_{key}.parquet"
    if out.exists() and not refresh:
        return pd.read_parquet(out)
    cand = simulate_candidates(cfg, features(cfg) if feats is None else feats)
    out.parent.mkdir(parents=True, exist_ok=True)
    cand.to_parquet(out, index=False)
    return cand


def simulate_candidates(cfg: dict, df: pd.DataFrame) -> pd.DataFrame:
    """The candidate table of a feature panel, without touching the cache (the live list uses this directly)."""
    lv_cfg = cfg["levels"]
    window, hold = lv_cfg.get("entry_window_days", 1), lv_cfg["max_hold_days"]
    K = window + hold - 1
    bars = forward_bars(df, K)
    base = df["tradable"].values & df["tc"].notna().values & decision_day(df, cfg)
    parts = []
    for et in cfg["levels"]["entry_types"]:
        lv = levels.compute(df, cfg, et)
        rows = np.flatnonzero(base & lv["levels_ok"].values)
        sub = df.iloc[rows][CAND_COLS].reset_index(drop=True)
        L = lv.iloc[rows].reset_index(drop=True)
        r = sim.simulate(L["entry"].values, L["sl"].values, L["t1"].values, L["t2"].values,
                         np.full(len(rows), et), *(b[rows] for b in bars),
                         t1_fraction=lv_cfg["t1_fraction"], cancel_on_gap=lv_cfg["cancel_on_gap"],
                         window=window, hold=hold)
        sub = pd.concat([sub, L.drop(columns="levels_ok")], axis=1)
        for k in ("status", "fill", "gross", "exit_avg", "exit_reason", "days_held", "hit_sl", "hit_t1", "hit_t2",
                  "reach_t2", "sell_orders", "fill_bar", "exit_bar"):
            sub[k] = r[k]
        for k in range(K):
            sub[f"mtm{k}"] = r["mtm"][:, k]
        sub = finish(sub, cfg)
        parts.append(sub)
        log.info("candidates %s: %d rows, filled %d", et, len(sub), int((sub["status"] == sim.FILLED).sum()))
    return pd.concat(parts, ignore_index=True)


def finish(sub: pd.DataFrame, cfg: dict, size_mult=1.0, stress: float | None = None) -> pd.DataFrame:
    """Quantity, rupee P&L, costs, R after costs and the return contribution on the capital base."""
    q, raw_e, raw_risk = levels.size(sub["entry"].values, sub["sl"].values, sub["adj_factor"].values, cfg, size_mult)
    f = sub["adj_factor"].values
    filled = sub["status"].values == sim.FILLED
    q = np.where(filled, q, 0.0)
    buy = q * np.nan_to_num(sub["fill"].values) / f
    sell = q * np.nan_to_num(sub["exit_avg"].values) / f
    pnl = q * np.nan_to_num(sub["gross"].values) / f
    so = sub["sell_orders"].values
    same_day = sub["days_held"].values <= 1          # bought and sold in one session = intraday (FR-COST-02)
    cost = np.where(same_day, costs.trade_cost(buy, sell, cfg, "intraday", stress, so),
                    costs.trade_cost(buy, sell, cfg, "delivery", stress, so))
    cost = np.where(q > 0, cost, 0.0)
    sub = sub.copy()
    # daily return on the capital base for each bar from the decision day: mark to market, costs on the exit bar
    mt = sub[[c for c in sub.columns if c.startswith("mtm")]].to_numpy(float)
    cum = np.nan_to_num(mt)
    inc = np.diff(np.c_[np.zeros(len(sub)), cum], axis=1)
    inc *= (q / f)[:, None] / cfg["sizing"]["capital"]
    eb = sub["exit_bar"].values
    inc[np.arange(len(sub))[q > 0], eb[q > 0]] -= cost[q > 0] / cfg["sizing"]["capital"]
    for k in range(inc.shape[1]):
        sub[f"ret{k}"] = inc[:, k]
    sub["qty"], sub["pnl"], sub["cost"] = q, pnl, cost
    with np.errstate(divide="ignore", invalid="ignore"):
        sub["R_gross"] = np.where(q > 0, sub["gross"].values / (sub["entry"].values - sub["sl"].values), np.nan)
        sub["R_net"] = np.where(q > 0, (pnl - cost) / (q * raw_risk), np.nan)
    sub["ret"] = (pnl - cost) / cfg["sizing"]["capital"]
    sub["traded"] = q > 0
    return sub


def select(cand: pd.DataFrame, mask, score, cfg: dict, top_n: int | None = None) -> pd.DataFrame:
    """Daily top N by score (higher is better), at most max_per_sector per sector (FR-RANK-03/04).
    Every chosen order counts toward N, filled or not, since the list is published before the open."""
    rk = cfg["ranking"]
    n = top_n or rk["top_n"]
    c = cand[np.asarray(mask)].copy()
    c["score"] = np.asarray(score)[np.asarray(mask)] if np.ndim(score) else score
    c = c.sort_values(["date", "score", "symbol"], ascending=[True, False, True])
    c = c.drop_duplicates(["date", "symbol"])                       # one entry type per stock and day
    c = c[c.groupby(["date", "sector"]).cumcount() < rk["max_per_sector"]]
    c = c[c.groupby("date").cumcount() < n]
    c["rank"] = c.groupby("date").cumcount() + 1
    return c


def decision_day(df: pd.DataFrame, cfg: dict) -> np.ndarray:
    """New orders are placed on the first session of each CPR period (every session for daily CPR)."""
    if cfg["cpr"]["timeframe"] == "daily":
        return np.ones(len(df), bool)
    d = pd.Series(np.sort(df["date"].unique()))
    per = cpr.period_key(d, cfg["cpr"]["timeframe"])
    first = set(d[per.ne(per.shift())])
    return df["date"].isin(first).values


def bar_returns(trades: pd.DataFrame) -> tuple[np.ndarray, np.ndarray]:
    """(sessions, returns) pairs for every bar of every trade: session = decision session + bar."""
    cols = sorted((c for c in trades.columns if re.fullmatch(r"ret\d+", c)), key=lambda c: int(c[3:]))
    sess = trades["sess"].to_numpy()[:, None] + np.arange(len(cols))
    return sess.ravel(), trades[cols].to_numpy(float).ravel()


def daily_returns(trades: pd.DataFrame, cal: pd.DatetimeIndex, sessions: pd.DatetimeIndex) -> pd.Series:
    """Daily portfolio return, marked to market (FR-BT-04), on the days of cal. sessions = the full NSE calendar
    that the panel's sess numbers index."""
    s, r = bar_returns(trades[trades["traded"]])
    ok = s < len(sessions)
    tot = pd.Series(r[ok]).groupby(sessions[s[ok]]).sum()
    return tot.reindex(cal).fillna(0.0)


def max_drawdown(daily: pd.Series) -> float:
    eq = (1 + daily).cumprod()
    return float((eq / eq.cummax() - 1).min())


def metrics(trades: pd.DataFrame, daily: pd.Series) -> dict:
    t = trades[trades["traded"]]
    R = t["R_net"]
    pos, neg = R[R > 0].sum(), -R[R < 0].sum()
    sd = daily.std()
    return {"days": len(daily), "trades": len(t), "orders": len(trades),
            "fill_rate": len(t) / len(trades) if len(trades) else np.nan,
            "total_return": float((1 + daily).prod() - 1), "mean_daily_bp": float(daily.mean() * 1e4),
            "sharpe": float(daily.mean() / sd * np.sqrt(250)) if sd > 0 else np.nan,
            "max_drawdown": max_drawdown(daily), "exp_R": float(R.mean()) if len(t) else np.nan,
            "exp_R_gross": float(t["R_gross"].mean()) if len(t) else np.nan,
            "win_rate": float((R > 0).mean()) if len(t) else np.nan,
            "profit_factor": float(pos / neg) if neg > 0 else np.nan,
            "pct_days_in_market": float((daily != 0).mean()),
            "cost_R": float((t["cost"] / (t["qty"] * (t["entry"] - t["sl"]) / t["adj_factor"])).mean()) if len(t) else np.nan}
