import numpy as np
import pandas as pd
import pytest

from cprml import config as C
from cprml import data, validate as V


def test_overseas_value_used_from_first_india_session(tmp_path, monkeypatch):
    cal = pd.DatetimeIndex(["2024-01-02", "2024-01-03", "2024-01-04"])
    f = tmp_path / "x.csv"
    pd.DataFrame({"date": ["2024-01-02", "2024-01-03"], "close": [1.0, 2.0],
                  "first_india_session": ["2024-01-03", "2024-01-04"]}).to_csv(f, index=False)
    cfg = {"paths": {"market": str(tmp_path)}}
    monkeypatch.setattr(C, "ROOT", tmp_path)
    s = data.market_series(cfg, "x.csv", ["close"], cal, "sp_")
    assert np.isnan(s["sp_close"][0]) and s["sp_close"][1] == 1.0 and s["sp_close"][2] == 2.0


def test_indian_series_without_column_is_next_session(tmp_path, monkeypatch):
    cal = pd.DatetimeIndex(["2024-01-02", "2024-01-03"])
    pd.DataFrame({"date": ["2024-01-02"], "net": [5.0]}).to_csv(tmp_path / "f.csv", index=False)
    monkeypatch.setattr(C, "ROOT", tmp_path)
    s = data.market_series({"paths": {"market": str(tmp_path)}}, "f.csv", ["net"], cal, "f_")
    assert np.isnan(s["f_net"][0]) and s["f_net"][1] == 5.0


def test_holdout_year_is_refused():
    cfg = C.load()
    with pytest.raises(V.HoldoutError):
        V.period_mask(cfg, pd.Series(pd.to_datetime(["2026-01-05"])), [10])


def test_year_bounds():
    cfg = C.load()
    assert C.year_bounds(cfg, 1) == (pd.Timestamp("2016-12-19"), pd.Timestamp("2017-12-18"))
    assert C.year_bounds(cfg, 10) == (pd.Timestamp("2025-12-19"), pd.Timestamp("2026-12-18"))


def test_random_entries_reproducible():
    d = pd.bdate_range("2024-01-01", periods=5)
    pool = pd.DataFrame({"date": np.repeat(d, 10), "ret": np.arange(50) / 1e4, "traded": True})
    counts = pd.Series(2, index=d)
    a = V.random_daily(pool, counts, d, 5, 7)
    assert np.array_equal(a, V.random_daily(pool, counts, d, 5, 7))
    s0, s1 = np.round(a[:, 0] * 1e4), np.round(a[:, 1] * 1e4)          # two distinct picks from that day only
    assert ((s0 >= 1) & (s0 <= 17)).all() and ((s1 >= 21) & (s1 <= 37)).all()


def test_bootstrap_detects_positive_mean():
    x = np.random.default_rng(0).normal(5e-4, 1e-3, 500)
    assert V.block_bootstrap(x, 20, 2000, 1)["ci_lo_bp"] > 0


def test_daily_returns_mark_to_market_over_bars():
    from cprml import backtest as B
    sessions = pd.bdate_range("2024-01-01", periods=6)
    t = pd.DataFrame({"sess": [1], "traded": [True], "ret0": [0.001], "ret1": [-0.002], "ret2": [0.004]})
    d = B.daily_returns(t, sessions[:5], sessions)
    assert list(np.round(d.values * 1e4)) == [0, 10, -20, 40, 0]


def test_same_day_exit_uses_intraday_costs():
    from cprml import backtest as B
    cfg = C.load()
    row = {"entry": 100.0, "sl": 99.0, "adj_factor": 1.0, "status": 2, "fill": 100.0, "exit_avg": 102.0, "gross": 2.0,
           "sell_orders": 1, "exit_bar": 0, "mtm0": 2.0, "mtm1": 2.0}
    a = B.finish(pd.DataFrame([{**row, "days_held": 1}]), cfg)
    b = B.finish(pd.DataFrame([{**row, "days_held": 2}]), cfg)
    assert a["cost"][0] < b["cost"][0]                                   # delivery STT is far higher
    assert a["ret0"][0] + a["ret1"][0] == pytest.approx(a["ret"][0])


def test_holdout_run_refused_once_locked(tmp_path):
    from cprml import holdout
    lock = tmp_path / "HOLDOUT_USED.json"
    lock.write_text('{"run_at": "earlier"}')
    cfg = {"paths": {"holdout_lock": str(lock)}}
    with pytest.raises(V.HoldoutError):
        holdout.run(cfg, "x")
