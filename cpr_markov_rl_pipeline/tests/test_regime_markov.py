import numpy as np
import pandas as pd
import pytest
from hmmlearn.hmm import GaussianHMM

from cprml import markov, regime


def _model():
    rng = np.random.default_rng(0)
    X = np.r_[rng.normal(-1, 0.5, (200, 2)), rng.normal(1, 0.5, (200, 2)), rng.normal(0, 0.3, (200, 2))]
    m = GaussianHMM(3, covariance_type="diag", n_iter=20, random_state=0).fit(X)
    return m, X


def test_forward_filter_equals_last_posterior_of_prefix():
    """FR-REG-03: the filtered probability at t equals hmmlearn's posterior at the end of the prefix x_1..x_t."""
    m, X = _model()
    var = np.array([np.diag(c) for c in m.covars_])
    f = regime.forward_filter(X[None, :60], m.startprob_, m.transmat_, m.means_, var)[0]
    for t in (0, 10, 59):
        assert np.allclose(f[t], m.predict_proba(X[: t + 1])[-1], atol=1e-6)


def test_forward_filter_ignores_future_and_smoothing_differs():
    m, X = _model()
    var = np.array([np.diag(c) for c in m.covars_])
    a = regime.forward_filter(X[None, :100], m.startprob_, m.transmat_, m.means_, var)[0]
    Y = X[:100].copy()
    Y[50:] *= -3
    b = regime.forward_filter(Y[None], m.startprob_, m.transmat_, m.means_, var)[0]
    assert np.allclose(a[:50], b[:50])
    assert not np.allclose(a[:50], m.predict_proba(X[:100])[:50], atol=1e-3)   # smoothed probs would leak


def test_missing_observation_predicts_only():
    m, X = _model()
    var = np.array([np.diag(c) for c in m.covars_])
    Z = X[None, :5].copy()
    Z[0, 3] = np.nan
    f = regime.forward_filter(Z, m.startprob_, m.transmat_, m.means_, var)[0]
    assert np.allclose(f[3], f[2] @ m.transmat_)


def _cand(rows):
    base = {"entry_type": "tc", "traded": True, "symbol": "X", "cell": "above|narrow|sideways", "rr_t1": 2.0,
            "exit_bar": 0, "reach_t2": False, "t1": 103.0, "t2": 105.0, "sl": 99.0, "R_gross": 1.0, "R_net": 0.9}
    return pd.DataFrame([{**base, **r} for r in rows])


CFG = {"markov": {"half_life_sessions": 250, "prior_strength": 0.0, "min_obs": 30}}


def test_only_trades_closed_before_the_decision_count():
    """FR-MKV-07: a trade exiting on session 10 is invisible to a decision on session 10, visible on 11."""
    c = _cand([{"sess": 5, "exit_bar": 5, "exit_reason": "t1"},           # exits at 10
               {"sess": 10, "exit_reason": "sl", "traded": False},       # decision rows
               {"sess": 11, "exit_reason": "sl", "traded": False}])
    c.loc[0, "exit_bar"] = 5
    h = markov.hit_rates(c, CFG)
    assert np.isnan(h.loc[1, "p_t1"])
    assert h.loc[2, "p_t1"] == pytest.approx(1.0)


def test_decay_weights_recent_trades_more():
    c = _cand([{"sess": 0, "exit_reason": "sl"}, {"sess": 250, "exit_reason": "t1"},
               {"sess": 251, "exit_reason": "sl", "traded": False}])
    h = markov.hit_rates(c, CFG)
    # weights at decision 251: sl trade 2^(-251/250), t1 trade 2^(-1/250) -> p_t1 = 2/3 (about)
    w_sl, w_t1 = 2 ** (-251 / 250), 2 ** (-1 / 250)
    assert h.loc[2, "p_t1"] == pytest.approx(w_t1 / (w_t1 + w_sl))


def test_rr_band_labels():
    b = markov.rr_band([1.5, 1.7, 1.99, 2.0, 3.1, np.nan], [1.7, 2.0, 2.5])
    assert list(b) == ["rr<1.7", "rr1.7-2", "rr1.7-2", "rr2-2.5", "rr>=2.5", None]
    assert set(markov.rr_band([1.6, 2.4], [])) == {"rr_all"}


def test_tables_are_split_by_rr_band():
    """A far-target win must not raise P(T1) for a near-target decision (and vice versa)."""
    cfg = {"markov": {**CFG["markov"], "rr_band_edges": [2.0]}}
    c = _cand([{"sess": 0, "exit_reason": "t1", "rr_t1": 3.0},
               {"sess": 1, "exit_reason": "sl", "rr_t1": 1.6},
               {"sess": 5, "exit_reason": "sl", "traded": False, "rr_t1": 1.6},
               {"sess": 5, "exit_reason": "sl", "traded": False, "rr_t1": 3.0}])
    h = markov.hit_rates(c, cfg)
    assert h.loc[2, "p_t1"] == pytest.approx(0.0) and h.loc[3, "p_t1"] == pytest.approx(1.0)
    assert h.loc[2, "rr_band"] == "rr<2" and h.loc[3, "rr_band"] == "rr>=2"
