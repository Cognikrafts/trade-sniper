"""Validation (spec section 8): periods, holdout lock, variant selections, statistical tests.

Phase 1 holds Variant R (random entries) and Variant A (plain CPR rules); later variants add their own selections.
The final holdout year (Y10) can only be evaluated through run_holdout(), which writes a lock file first and refuses
a second run (FR-VAL-03).
"""
from __future__ import annotations

import json
import math

import numpy as np
import pandas as pd
from scipy import stats

from . import backtest as B
from . import config as C


# ---------------------------------------------------------------------------------------------- periods / holdout
class HoldoutError(RuntimeError):
    pass


def check_years(cfg: dict, years: list[int], holdout: bool = False) -> None:
    last = cfg["years"]["count"]
    if last in years and not holdout:
        raise HoldoutError(f"Y{last} is the final holdout: only run_holdout() may evaluate it (FR-VAL-03)")


def period_mask(cfg: dict, dates: pd.Series, years: list[int], holdout: bool = False) -> np.ndarray:
    check_years(cfg, years, holdout)
    y = C.year_of(cfg, dates).values
    return np.isin(y, years)


def calendar(sessions: pd.DatetimeIndex, cfg: dict, years: list[int], holdout: bool = False) -> pd.DatetimeIndex:
    return sessions[period_mask(cfg, pd.Series(sessions), years, holdout)]


def holdout_lock(cfg: dict, info: dict) -> None:
    p = C.path(cfg, "holdout_lock")
    if p.exists():
        raise HoldoutError(f"the holdout was already run ({p.read_text()[:200]}); re-running it is not allowed")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({**info, "at": pd.Timestamp.now().isoformat()}, indent=2))


# ---------------------------------------------------------------------------------------------------- variants
def a_rules(cand: pd.DataFrame, cfg: dict) -> tuple[np.ndarray, np.ndarray]:
    va = cfg["variant_a"]
    m = (cand["entry_type"] == va["entry_type"]) & cand["relation"].isin(va["relations"]) \
        & cand["width_class"].isin(va["width_classes"])
    if va["close_above_tc"]:
        m &= cand["prev_pos"] == "above"
    score = -cand["width_rank"].values if va["rank_by"] == "width_pct" else cand[va["rank_by"]].values
    return m.values, score


def variant_a(cand: pd.DataFrame, cfg: dict) -> pd.DataFrame:
    m, score = a_rules(cand, cfg)
    return B.select(cand, m, score, cfg)


def b_rules(cand: pd.DataFrame, cfg: dict, params: dict) -> tuple[np.ndarray, np.ndarray]:
    """Variant B's mask and score: needs the columns from markov.attach / markov.hit_rates."""
    m = cand["entry_type"].eq("tc").values & cand["ev_R"].notna().values
    m &= (cand["ev_R"] >= params["min_ev_R"]).values & (cand["p_t1"] >= params["min_p_t1"]).values
    m &= ~cand["prev_regime"].isin(params["skip_regimes"]).values
    if params["scope"] == "a_rules":
        m &= a_rules(cand, cfg)[0]
    return m, cand[cfg["variant_b"]["rank_by"]].values


def variant_b(cand: pd.DataFrame, cfg: dict, params: dict) -> pd.DataFrame:
    """A + HMM regime + Markov filter."""
    m, score = b_rules(cand, cfg, params)
    return B.select(cand, m, score, cfg)


def variant_g(cand: pd.DataFrame, cfg: dict, mask: np.ndarray, score: np.ndarray, fl: pd.DataFrame,
              mood_action: str) -> pd.DataFrame:
    """A base variant (mask, score) + global mood + event rules (the "+G" step of the ladder).
    fl = events.flags(...) on cand's index. Blocks act before the top-N pick (the next setup takes the slot);
    size factors act on the chosen trades, which are then re-costed."""
    m = np.asarray(mask).copy()
    if cfg["variant_g"]["events_on"]:
        m &= ~fl["results_block"].values
    mc = fl["mood_class"].values
    if mood_action == "skip_risk_off":
        m &= mc != "risk_off"
    elif mood_action == "risk_on_only":
        m &= mc == "risk_on"
    elif mood_action == "skip_negative":
        m &= fl["mood"].values >= 0
    elif mood_action not in ("none", "half_risk_off"):
        raise ValueError(mood_action)
    sel = B.select(cand, m, score, cfg)
    f = fl.loc[sel.index]
    size = f["event_size"].values if cfg["variant_g"]["events_on"] else np.ones(len(sel))
    if mood_action == "half_risk_off":
        size = size * np.where(f["mood_class"].values == "risk_off", 0.5, 1.0)
    out = B.finish(sel, cfg, size_mult=size)
    out["size_mult"] = size
    return out


def stocks_won(new: pd.DataFrame, old: pd.DataFrame) -> tuple[float, int]:
    """Share of stocks traded by both variants where the new one earned more per trade (gate check 5)."""
    a = new[new["traded"]].groupby("symbol")["R_net"].mean()
    b = old[old["traded"]].groupby("symbol")["R_net"].mean()
    both = a.index.intersection(b.index)
    d = (a[both] - b[both])[lambda x: x.abs() > 1e-9]          # identical trades are neither a win nor a loss
    return (float((d > 0).mean()) if len(d) else np.nan), len(d)


def gate(diff_boot: dict, dsr: float, years_won: int, n_years: int, stocks: float, dd_new: float, dd_old: float,
         stress_diff: float, rand_pct: list[float]) -> pd.DataFrame:
    """Acceptance gate (section 8.5). Seeds and the holdout are reported as not applicable / pending here."""
    rows = [
        (1, "Bootstrap 95% CI of the daily return difference", f"{diff_boot['ci_lo_bp']:.2f} .. {diff_boot['ci_hi_bp']:.2f} bp", diff_boot["ci_lo_bp"] > 0),
        (2, "Deflated Sharpe probability >= 0.95", f"{dsr:.3f}", dsr >= 0.95),
        (3, "Median seed beats the simpler variant", "n/a (no random seeds in B)", None),
        (4, "Test years won (3 of 4 incl. holdout)", f"{years_won} of {n_years} (holdout pending)", years_won >= n_years),
        (5, "Stocks won >= 60%", f"{100 * stocks:.0f}%", stocks >= 0.60),
        (6, "Max drawdown no more than 20% worse", f"{100 * dd_new:.1f}% vs {100 * dd_old:.1f}%", abs(dd_new) <= 1.2 * abs(dd_old)),
        (7, "Still beats it at 1.5x costs", f"{stress_diff:+.2f} bp/day", stress_diff > 0),
        (8, "Above the 95th percentile of random entries", ", ".join(f"{p:.0f}" for p in rand_pct), all(p >= 95 for p in rand_pct)),
        (9, "Final holdout (Y10) beats it", "pending (run once at the end)", None)]
    return pd.DataFrame(rows, columns=["#", "check", "value", "pass"])


def random_daily(pool: pd.DataFrame, counts: pd.Series, cal: pd.DatetimeIndex, runs: int, seed: int,
                 sessions: pd.DatetimeIndex | None = None) -> np.ndarray:
    """Variant R / FR-VAL-06: per decision day, the same number of orders as the variant, drawn at random from every
    candidate with valid levels (same entry, SL and target rules). Returns (runs, len(cal)) daily returns, each
    trade's return spread over its bars (marked to market)."""
    p = pool[pool["date"].isin(cal)]
    dd = pd.DatetimeIndex(np.sort(p["date"].unique()))
    day = dd.get_indexer(p["date"])
    need = counts.reindex(dd).fillna(0).astype(int).values[day]
    if sessions is None:                                   # one bar per trade on its own day
        ret = np.where(p["traded"].values, p["ret"].values, 0.0)[:, None]
        pos = cal.get_indexer(p["date"])[:, None]
    else:
        s, r = B.bar_returns(p)
        nb = len(s) // max(len(p), 1)
        s, r = s.reshape(len(p), nb), r.reshape(len(p), nb)
        ret = np.where(p["traded"].values[:, None], r, 0.0)
        idx = cal.get_indexer(sessions[np.minimum(s, len(sessions) - 1).ravel()]).reshape(s.shape)
        pos = np.where(s < len(sessions), idx, -1)
    rng = np.random.default_rng(seed)
    out = np.zeros((runs, len(cal)))
    order0 = np.argsort(day, kind="stable")
    d0 = day[order0]
    starts = np.searchsorted(d0, np.arange(len(dd)))
    for i in range(runs):
        key = rng.random(len(p))
        o = order0[np.lexsort((key[order0], d0))]
        rank = np.arange(len(o)) - starts[day[o]]
        take = o[rank < need[o]]
        pp, rr = pos[take].ravel(), ret[take].ravel()
        ok = pp >= 0
        out[i] = np.bincount(pp[ok], weights=rr[ok], minlength=len(cal))
    return out


# ------------------------------------------------------------------------------------------------- statistics
def block_bootstrap(diff: np.ndarray, block: int, resamples: int, seed: int) -> dict:
    """Paired circular block bootstrap of the mean daily return difference (FR-VAL-05)."""
    diff = np.asarray(diff, float)
    n = len(diff)
    rng = np.random.default_rng(seed)
    nb = math.ceil(n / block)
    st = rng.integers(0, n, size=(resamples, nb))
    idx = (st[:, :, None] + np.arange(block)).reshape(resamples, -1)[:, :n] % n
    means = diff[idx].mean(axis=1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {"mean_bp": diff.mean() * 1e4, "ci_lo_bp": lo * 1e4, "ci_hi_bp": hi * 1e4, "p_le_0": float((means <= 0).mean())}


def deflated_sharpe(daily: np.ndarray, trial_sharpes: list[float] | np.ndarray) -> float:
    """Probability that the true Sharpe is above the best expected from N trials (Bailey and Lopez de Prado).
    Sharpes are per-period (daily), not annualised (FR-VAL-07)."""
    x = np.asarray(daily, float)
    n = len(x)
    sr = x.mean() / x.std(ddof=1)
    tr = np.asarray(trial_sharpes, float)
    N = max(len(tr), 1)
    var = tr.var(ddof=1) if N > 1 else 0.0
    emc = 0.5772156649
    sr0 = math.sqrt(var) * ((1 - emc) * stats.norm.ppf(1 - 1 / N) + emc * stats.norm.ppf(1 - 1 / (N * math.e))) if N > 1 else 0.0
    sk, ku = stats.skew(x), stats.kurtosis(x, fisher=False)
    den = math.sqrt(max(1 - sk * sr + (ku - 1) / 4 * sr ** 2, 1e-12))
    return float(stats.norm.cdf((sr - sr0) * math.sqrt(n - 1) / den))


def min_trades_for(delta_R: float, sd_R: float, alpha: float = 0.05, power: float = 0.8) -> int:
    """Paired trades needed to detect a mean R improvement of delta_R (FR-VAL-09)."""
    z = stats.norm.ppf(1 - alpha / 2) + stats.norm.ppf(power)
    return int(math.ceil((z * sd_R / delta_R) ** 2))
