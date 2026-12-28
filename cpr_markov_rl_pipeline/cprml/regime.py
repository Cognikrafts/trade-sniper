"""HMM regime detection (FR-REG-01..06).

A pooled 3-state Gaussian HMM (diagonal covariance) on per-stock, per-period observations:
  stock: log return, log range (High/Low), log CPR width;  market: India VIX (log), breadth (% of all EQ stocks up).
It is refitted every `retrain_months` on the previous `window_years` of completed periods (FR-REG-04). The
probabilities for periods in [Q, next Q) come from the model fitted at Q, using a forward filter only (FR-REG-03):
alpha_t depends on observations up to t. States are labelled each refit by their mean stock return: highest =
trending_up, lowest = trending_down, middle = sideways (FR-REG-05). A period's regime is known at its close, so the
decision for period p uses the regime of p-1 (column prev_regime).
"""
from __future__ import annotations

import logging
import warnings

import numpy as np
import pandas as pd
from hmmlearn.hmm import GaussianHMM

from . import config as C
from . import cpr

log = logging.getLogger(__name__)
LABELS = np.array(["trending_down", "sideways", "trending_up"])
FEATS = ["ret", "rng", "width", "vix", "breadth"]


def period_obs(cfg: dict, feats: pd.DataFrame, prices: pd.DataFrame) -> pd.DataFrame:
    """One row per (symbol, period) with the HMM observation vector."""
    tf = cfg["cpr"]["timeframe"]
    per = (feats.groupby(["symbol", "period"], sort=True)
           .agg(H=("adj_high", "max"), L=("adj_low", "min"), C=("adj_close", "last"), width_pct=("width_pct", "last"),
                end=("date", "max")).reset_index())
    per["ret"] = np.log(per["C"] / per.groupby("symbol")["C"].shift(1))
    per["rng"] = np.log(per["H"] / per["L"])
    per["width"] = np.log(per["width_pct"].clip(lower=1e-3))
    # market inputs (FR-REG-02): breadth from every EQ stock in the bhavcopy, VIX from NSE
    px = prices[prices["series"].astype(str) == "EQ"][["symbol", "date", "adj_close"]].copy()
    px["period"] = cpr.period_key(px["date"], tf)
    last = px.groupby(["symbol", "period"], observed=True)["adj_close"].last().reset_index()
    last["up"] = last.groupby("symbol", observed=True)["adj_close"].pct_change() > 0
    breadth = last.groupby("period")["up"].mean().rename("breadth")
    vix = pd.read_csv(C.path(cfg, "market") / "india_vix/india_vix/india_vix.csv", parse_dates=["date"])
    vix["period"] = cpr.period_key(vix["date"], tf)
    vix = np.log(vix.groupby("period")["close"].last()).rename("vix")
    per = per.join(breadth, on="period").join(vix, on="period")
    return per


def _loglik(X, means, var):
    return -0.5 * (np.log(2 * np.pi * var).sum(1)[None, :]
                   + (((X[:, None, :] - means[None, :, :]) ** 2) / var[None, :, :]).sum(2))


def forward_filter(Xg: np.ndarray, start, trans, means, var) -> np.ndarray:
    """Filtered state probabilities P(s_t | x_1..x_t). Xg: (n_seq, T, d) with NaN rows for missing periods (no
    update, prediction only). Before a sequence's first observation the probabilities are NaN."""
    n, T, d = Xg.shape
    k = len(start)
    out = np.full((n, T, k), np.nan)
    alpha = np.full((n, k), np.nan)
    for t in range(T):
        x = Xg[:, t, :]
        obs = ~np.isnan(x).any(1)
        started = ~np.isnan(alpha[:, 0])
        prior = np.where(started[:, None], alpha @ trans, start[None, :])
        ll = np.zeros((n, k))
        if obs.any():
            ll[obs] = _loglik(x[obs], means, var)
        ll -= ll.max(1, keepdims=True)
        post = prior * np.exp(ll)
        post /= post.sum(1, keepdims=True)
        alpha = np.where(obs[:, None], post, np.where(started[:, None], prior, np.nan))
        out[:, t] = alpha
    return out


def fit(X: np.ndarray, lengths: list[int], cfg: dict, seed: int) -> GaussianHMM:
    r = cfg["regime"]
    m = GaussianHMM(n_components=r["n_states"], covariance_type="diag", n_iter=r["n_iter"], random_state=seed,
                    tol=1e-3, min_covar=1e-4)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        m.fit(X, lengths)
    return m


def obs_grid(obs: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """(symbols, periods, observations as symbol x period x feature)."""
    periods = np.sort(obs["period"].unique())
    syms = np.sort(obs["symbol"].unique())
    si = pd.Index(syms).get_indexer(obs["symbol"])
    ti = pd.Index(periods).get_indexer(obs["period"])
    grid = np.full((len(syms), len(periods), len(FEATS)), np.nan)
    grid[si, ti] = obs[FEATS].to_numpy(float)
    return syms, periods, grid


def fit_quarter(cfg: dict, grid: np.ndarray, periods: np.ndarray, q: pd.Timestamp, mid: int) -> dict:
    """The model fitted at q on the window before it, as plain arrays; only {"n_seq": n} when too few stocks qualify."""
    r = cfg["regime"]
    # train: periods completed before q (a period starting before q may still be open at q: drop the last one)
    lo = q - pd.DateOffset(years=r["window_years"])
    tr_t = np.flatnonzero((periods >= np.datetime64(lo)) & (periods < np.datetime64(q)))[:-1]
    block = grid[:, tr_t]
    mu, sd = np.nanmean(block.reshape(-1, len(FEATS)), 0), np.nanstd(block.reshape(-1, len(FEATS)), 0)
    Z = (block - mu) / sd
    seqs, lengths = [], []
    for s in range(len(grid)):
        z = Z[s]
        z = z[~np.isnan(z).any(1)]
        if len(z) >= r["min_seq"]:
            seqs.append(z)
            lengths.append(len(z))
    if len(seqs) < r.get("min_stocks", 50):                # e.g. before India VIX history starts (19-Dec-2016)
        return {"n_seq": len(seqs)}
    m = fit(np.vstack(seqs), lengths, cfg, cfg["validation"]["seed"] + mid)
    return {"n_seq": len(seqs), "model_id": mid, "train_obs": int(sum(lengths)), "mu": mu, "sd": sd,
            "start": m.startprob_, "trans": m.transmat_, "means": m.means_,
            "var": np.array([np.diag(c) for c in m.covars_]),
            "order": np.argsort(m.means_[:, FEATS.index("ret")])}      # down, side, up


def quarter_probs(m: dict, grid: np.ndarray, periods: np.ndarray, q, nq) -> tuple[np.ndarray, np.ndarray]:
    """Filtered (down, side, up) probabilities of the periods in [q, nq) from the model fitted at q."""
    apply_t = np.flatnonzero((periods >= np.datetime64(q)) & (periods < np.datetime64(nq)))
    if not len(apply_t):
        return apply_t, np.empty((len(grid), 0, 3))
    filt = forward_filter((grid[:, :apply_t[-1] + 1] - m["mu"]) / m["sd"], m["start"], m["trans"], m["means"], m["var"])
    return apply_t, filt[:, apply_t][:, :, m["order"]]


def regimes(cfg: dict, obs: pd.DataFrame) -> tuple[pd.DataFrame, list[dict]]:
    """Rolling quarterly refits; returns per (symbol, period): p_down, p_side, p_up, regime, model_id."""
    r = cfg["regime"]
    syms, periods, grid = obs_grid(obs)
    out = np.full((len(syms), len(periods), 3), np.nan)
    model_of = np.full(len(periods), -1)
    first = pd.Timestamp(periods[0]) + pd.DateOffset(years=r["min_years"])
    q = pd.Timestamp(first.year, ((first.month - 1) // 3) * 3 + 1, 1)
    if q < first:
        q += pd.DateOffset(months=r["retrain_months"])
    end = pd.Timestamp(periods[-1])
    mid = 0
    fits = []
    while q <= end:
        nq = q + pd.DateOffset(months=r["retrain_months"])
        m = fit_quarter(cfg, grid, periods, q, mid)
        if "means" not in m:
            log.info("HMM skipped at %s: only %d stocks with %d+ complete periods", q.date(), m["n_seq"], r["min_seq"])
            q = nq
            continue
        apply_t, probs = quarter_probs(m, grid, periods, q, nq)
        out[:, apply_t] = probs
        model_of[apply_t] = mid
        o = m["order"]
        fits.append({"model_id": mid, "fit_at": str(q.date()), "train_obs": m["train_obs"],
                     **{f"mean_ret_{LABELS[i]}": float(m["means"][o[i], 0] * m["sd"][0] + m["mu"][0]) for i in range(3)},
                     **{f"stay_{LABELS[i]}": float(m["trans"][o[i], o[i]]) for i in range(3)}})
        log.info("HMM %d fitted at %s on %d obs", mid, q.date(), m["train_obs"])
        mid += 1
        q = nq
    res = pd.DataFrame({"symbol": np.repeat(syms, len(periods)), "period": np.tile(periods, len(syms)),
                        "p_down": out[:, :, 0].ravel(), "p_side": out[:, :, 1].ravel(), "p_up": out[:, :, 2].ravel(),
                        "model_id": np.tile(model_of, len(syms))})
    res = res[res["p_up"].notna()].reset_index(drop=True)
    res["regime"] = LABELS[np.argmax(res[["p_down", "p_side", "p_up"]].to_numpy(), 1)]
    return res, fits
