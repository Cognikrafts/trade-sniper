"""Fill-day rules of replay() and of the plan simulation (python -m pytest watchlist_pipeline/tests)."""
import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "steps"))
import trade_engine as TE  # noqa: E402

P = {"entry": 100.0, "sl": 95.0, "t1": 105.0, "t2": 110.0, "qty": 10, "qty_t1": 5, "atr": 3.0}
FLAT = (100, 101, 99, 100)


def run(order, *bars, W=5, H=20, mode="breakeven"):
    fut = pd.DataFrame(list(bars), columns=["open", "high", "low", "close"])
    before = fut.copy()
    r = TE.replay({**P, "order": order}, fut, W, H, 0.0, mode)
    pd.testing.assert_frame_equal(fut, before)                       # the caller's bars are never changed
    return r


def test_limit_stopped_on_the_fill_day():
    r = run("LIMIT", (102, 103, 94, 96), (96, 120, 96, 119))
    assert r["filled"] and r["hit_sl"] and r["exit_reason"] == "sl"
    assert r["R_net"] == pytest.approx(-1) and r["days_held"] == 0


@pytest.mark.parametrize("order", ["LIMIT", "MARKET"])
def test_open_below_stop_is_cancelled(order):
    r = run(order, (94, 120, 90, 119), FLAT)
    assert not r["filled"] and r["complete"] and r["exit_reason"] == "cancelled" and np.isnan(r["R_net"])


def test_limit_morning_high_before_the_dip_is_not_t1():
    r = run("LIMIT", (104, 106, 99, 100), (100, 101, 94, 95))
    assert not r["hit_t1"] and r["hit_sl"] and r["days_held"] == 1


def test_limit_opened_below_entry_can_reach_t1_the_same_day():
    r = run("LIMIT", (99, 106, 98, 104), (104, 111, 103, 110))
    assert r["hit_t1"] and r["days_to_t1"] == 0 and r["hit_t2"]
    assert r["R_net"] == pytest.approx((0.5 * 6 + 0.5 * 11) / 5)


def test_buy_stop_fill_day():
    assert run("BUY-STOP", (99, 106, 98, 104), FLAT)["days_to_t1"] == 0      # the high follows the breakout
    assert run("BUY-STOP", (99, 101, 94, 100), FLAT)["hit_sl"]               # order unknown: SL first
    old_low = run("BUY-STOP", (94, 101, 93, 100), (100, 106, 99, 105))       # opened below SL: that low is old
    assert old_low["hit_t1"] and not old_low["hit_sl"]


def test_time_exit_still_h_sessions_after_the_fill():
    bars = [FLAT] * 3 + [(100, 102, 99, 102)] + [FLAT] * 3
    r = run("LIMIT", *bars, H=3)
    assert r["exit_reason"] == "time" and r["days_held"] == 3 and r["R_net"] == pytest.approx(0.4)
    assert run("LIMIT", *bars[:3], H=3)["exit_reason"] == "open"             # not enough bars yet


def test_t1_on_the_last_day_closes_the_rest_at_the_close():
    r = run("LIMIT", FLAT, FLAT, (100, 106, 99.5, 104), FLAT, H=2)
    assert r["complete"] and r["hit_t1"] and r["exit_reason"] == "time"
    assert r["R_net"] == pytest.approx((0.5 * 5 + 0.5 * 4) / 5)


class Paths:
    """Stands in for Simulator: hand-made or random log paths."""
    def __init__(self, bars, W, H):
        self.a, self.W, self.H = np.log(bars / 100.0), W, H      # relative to the last close

    def paths(self, mu):
        return tuple(self.a[:, :, k].copy() for k in range(4))


@pytest.mark.parametrize("mode", TE.MODES)
@pytest.mark.parametrize("kind,order,entry", [("limit", "LIMIT", 98.0), ("stop", "BUY-STOP", 102.0)])
def test_simulation_matches_replay(kind, order, entry, mode):
    """The simulation must score the same bars exactly as replay() does (limit / stop orders)."""
    W, H, N = 3, 6, 400
    rng = np.random.default_rng(1)
    o = np.zeros((N, W + H, 4))
    prev = np.full(N, 100.0)
    for d in range(W + H):
        op = prev * np.exp(rng.normal(0, 0.02, N))
        cl = op * np.exp(rng.normal(0, 0.02, N))
        hi = np.maximum(op, cl) * np.exp(np.abs(rng.normal(0, 0.012, N)))
        lo = np.minimum(op, cl) * np.exp(-np.abs(rng.normal(0, 0.012, N)))
        o[:, d] = np.column_stack([op, hi, lo, cl])
        prev = cl
    sl, t1, t2, atr = entry - 2, entry + 3, entry + 6, 2.0
    cfg = {"levels": {"min_t1_t2_gap_r": 0.5, "min_rr_t1": 0, "min_t1_pct": 0, "selection": "p_t1"},
           "costs": {"round_trip_pct": 0.0, "risk_aversion": 0.0, "reach_penalty_R": 0.0, "min_p_t2": 0.0},
           "after_t1": {"trail_atr": 2.0}, "sizing": {"capital": 1e6, "risk_per_trade_pct": 1, "max_position_pct": 20},
           "calib": {"after_t1_mode": mode, "platt_t1": {"a": 0, "b": 1}, "platt_sl": {"a": 0, "b": 1}, "min_p_t1": 0}}
    cfg["levels"]["t1_exit_fraction"] = 0.5
    ctx = {"results_penalty": 0.0, "atr": atr}
    plan = TE.evaluate_entry(Paths(o, W, H), 0, 100.0, entry, kind, [sl], lambda E, risk: [t1, t2], ctx, cfg)[0]
    base = {"entry": entry, "sl": sl, "t1": t1, "t2": t2, "qty": plan["qty"], "qty_t1": plan["qty_t1"], "atr": atr,
            "order": order}
    rs = pd.DataFrame([TE.replay(base, pd.DataFrame(b, columns=["open", "high", "low", "close"]), W, H, 0.0, mode)
                       for b in o])
    f = rs[rs.filled]
    assert (rs.exit_reason == "cancelled").any() == (kind == "limit") and (f.days_held == 0).any()
    assert plan["p_fill"] == pytest.approx(rs.filled.mean())
    assert plan["p_t1_raw"] == pytest.approx(f.hit_t1.mean())
    assert plan["p_sl_raw"] == pytest.approx(f.hit_sl.mean())
    assert plan["p_t2"] == pytest.approx(f.hit_t2.mean())
    assert plan["ev_R"] == pytest.approx(f.R_net.mean())
    assert not math.isnan(plan["exp_days_t1"])
