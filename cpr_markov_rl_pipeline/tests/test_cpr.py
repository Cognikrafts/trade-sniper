import numpy as np
import pandas as pd
import pytest

from cprml import cpr


def test_appendix_b_example():
    lv = cpr.levels_from_hlc(520, 500, 511)
    assert lv["pivot"] == pytest.approx(510.333, abs=1e-3)
    assert lv["bc"] == pytest.approx(510.0)
    assert lv["tc"] == pytest.approx(510.667, abs=1e-3)
    assert lv["r1"] == pytest.approx(520.667, abs=1e-3)
    assert lv["r2"] == pytest.approx(530.333, abs=1e-3)
    assert lv["s1"] == pytest.approx(500.667, abs=1e-3)
    assert lv["s2"] == pytest.approx(490.333, abs=1e-3)
    assert lv["width_pct"] == pytest.approx(0.1306, abs=1e-3)       # "0.13%" in Appendix B


def test_tc_bc_swap_when_close_below_mid():
    lv = cpr.levels_from_hlc(520, 500, 502)
    assert lv["tc"] >= lv["bc"]


def test_relations():
    tc, bc = np.array([12, 9, 10.5, 11, 10.5]), np.array([11, 8, 10.2, 9, 9.5])
    ptc, pbc = np.full(5, 10.8), np.full(5, 10.0)
    assert list(cpr.relation(tc, bc, ptc, pbc)) == ["higher", "lower", "inside", "outside", "overlap"]


def _bars(n=80, seed=0):
    rng = np.random.default_rng(seed)
    c = 100 * np.exp(np.cumsum(rng.normal(0, 0.01, n)))
    o = c * (1 + rng.normal(0, 0.003, n))
    h = np.maximum(o, c) * (1 + rng.uniform(0, 0.01, n))
    l = np.minimum(o, c) * (1 - rng.uniform(0, 0.01, n))
    d = pd.bdate_range("2020-01-01", periods=n)
    return pd.DataFrame({"date": d, "symbol": "X", "adj_open": o, "adj_high": h, "adj_low": l, "adj_close": c})


CFG = {"cpr": {"timeframe": "daily", "width_window": 50, "width_min_periods": 10, "narrow_pct": 0.3,
               "wide_pct": 0.7, "virgin_lookback": 50}}
KNOWN_BEFORE_OPEN = ["pivot", "bc", "tc", "r1", "r2", "s1", "s2", "width_pct", "width_rank", "width_class",
                     "relation", "prev_pos", "prev_virgin", "virgin_above_pct", "virgin_below_pct", "prev_high"]


@pytest.mark.parametrize("tf", ["daily", "weekly", "monthly"])
def test_previous_period_only(tf):
    """Leakage (8.6, NFR-01): changing day D's own bar must not change any feature known before D's open."""
    cfg = {"cpr": {**CFG["cpr"], "timeframe": tf}}
    df = _bars()
    base = cpr.features(df, cfg)
    i = 70
    if tf != "daily":        # first day of a period, so the period's levels come only from earlier periods
        per = cpr.period_key(df["date"], tf)
        i = int(np.flatnonzero(per.values != np.roll(per.values, 1))[-1])
    bumped = df.copy()
    bumped.loc[i:, ["adj_open", "adj_high", "adj_low", "adj_close"]] *= 1.5
    new = cpr.features(bumped, cfg)
    pd.testing.assert_frame_equal(base.loc[:i, KNOWN_BEFORE_OPEN], new.loc[:i, KNOWN_BEFORE_OPEN])


def test_atr_uses_previous_bars():
    df = _bars()
    a = cpr.atr(df, 14)
    b = df.copy()
    b.loc[60:, "adj_high"] *= 2
    assert np.allclose(a.loc[:60], cpr.atr(b, 14).loc[:60], equal_nan=True)
