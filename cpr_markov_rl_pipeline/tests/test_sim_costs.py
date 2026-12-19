import numpy as np
import pytest

from cprml import costs, sim


def run(o, h, l, c, entry=100, sl=99, t1=102, t2=104, kind="tc", f1=1.0):
    M = lambda v: np.array([v], float)                     # noqa: E731
    return sim.simulate([entry], [sl], [t1], [t2], [kind], M(o), M(h), M(l), M(c), t1_fraction=f1)


def test_gap_below_sl_cancels():
    r = run([98.5], [101], [98], [100])
    assert r["status"][0] == sim.CANCELLED


def test_gap_above_t1_cancels():
    assert run([102.5], [103], [101], [102])["status"][0] == sim.CANCELLED


def test_sl_first_when_both_in_bar():
    r = run([100.5], [103], [98.5], [101])
    assert r["exit_reason"][0] == "sl" and r["gross"][0] == pytest.approx(-1.0)


def test_t1_exit():
    r = run([100.5], [102.5], [99.5], [102])
    assert r["exit_reason"][0] == "t1" and r["gross"][0] == pytest.approx(2.0)


def test_limit_not_reached_is_unfilled():
    assert run([100.8], [101.5], [100.2], [101])["status"][0] == sim.UNFILLED


def test_stop_entry_from_below():
    r = run([99.5], [101], [99.2], [100.5])
    assert r["status"][0] == sim.FILLED and r["exit_reason"][0] == "time" and r["gross"][0] == pytest.approx(0.5)


def test_breakout_gap_fills_at_open():
    r = run([100.6], [101], [100.4], [100.9], kind="breakout")
    assert r["fill"][0] == pytest.approx(100.6) and r["gross"][0] == pytest.approx(0.3)


def test_multi_day_gap_through_stop_fills_at_open():
    o, h, l, c = [[100.5, 98.0]], [[101, 98.5]], [[99.8, 97.5]], [[100.4, 98]]
    r = sim.simulate([100], [99], [102], [104], ["tc"], *(np.array(x, float) for x in (o, h, l, c)))
    assert r["exit_reason"][0] == "sl" and r["gross"][0] == pytest.approx(-2.0) and r["days_held"][0] == 2


def test_partial_t1_then_breakeven():
    o, h, l, c = [[100.5, 101]], [[102.2, 101.5]], [[99.6, 99.9]], [[101, 100]]
    r = sim.simulate([100], [99], [102], [104], ["tc"], *(np.array(x, float) for x in (o, h, l, c)), t1_fraction=0.5)
    assert r["exit_reason"][0] == "be_stop" and r["gross"][0] == pytest.approx(1.0)


CFG = {"levels": {"max_hold_days": 1}, "costs": {"stress": 1.0, "intraday": {
    "brokerage_pct": 0.03, "brokerage_max": 20.0, "stt_buy_pct": 0.0, "stt_sell_pct": 0.025, "exchange_pct": 0.00297,
    "sebi_pct": 0.0001, "stamp_buy_pct": 0.003, "gst_pct": 18.0, "dp_per_sell": 0.0, "slippage_pct": 0.05}}}


def test_intraday_cost_one_lakh():
    brok = 20 + 20
    exch, sebi = 200000 * 0.00297 / 100, 200000 * 0.0001 / 100
    want = brok + 25 + exch + sebi + 3 + 0.18 * (brok + exch + sebi) + 100
    assert costs.trade_cost(100000, 100000, CFG) == pytest.approx(want)


def test_cost_stress_scales():
    base = costs.trade_cost(100000, 101000, CFG)
    assert costs.trade_cost(100000, 101000, CFG, stress=1.5) == pytest.approx(1.5 * base)


def test_order_fills_later_in_window_and_holds_from_fill():
    # order live 3 bars, hold 2 bars from the fill: fills on bar 1 (low reaches 100), time exit at bar 2's close
    o, h, l, c = [[101, 100.8, 101.0, 105]], [[101.5, 101.2, 101.5, 106]], [[100.5, 99.9, 100.5, 104]], [[101, 100.5, 101.2, 105]]
    r = sim.simulate([100], [99], [103], [105], ["tc"], *(np.array(x, float) for x in (o, h, l, c)), window=3, hold=2)
    assert r["fill_bar"][0] == 1 and r["exit_bar"][0] == 2 and r["exit_reason"][0] == "time"
    assert r["gross"][0] == pytest.approx(1.2) and r["days_held"][0] == 2
    assert np.isnan(r["mtm"][0, 0]) and r["mtm"][0, 1] == pytest.approx(0.5) and r["mtm"][0, 3] == pytest.approx(1.2)


def test_pending_order_cancelled_by_later_gap():
    o, h, l, c = [[101, 98.5]], [[101.5, 99]], [[100.5, 98]], [[101, 98.6]]
    r = sim.simulate([100], [99], [103], [105], ["tc"], *(np.array(x, float) for x in (o, h, l, c)), window=2, hold=1)
    assert r["status"][0] == sim.CANCELLED
