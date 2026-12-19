"""Mood and event rules: nothing known after the decision may be used."""
import numpy as np
import pandas as pd

from cprml import events, mood

CAL = pd.DatetimeIndex(pd.bdate_range("2024-01-01", periods=20))


def _feats(closes: dict) -> pd.DataFrame:
    rows = []
    for sym, cl in closes.items():
        for i, c in enumerate(cl):
            rows.append({"symbol": sym, "sess": i, "date": CAL[i], "adj_close": c, "member": True,
                         "pos_close_eod": "above" if c > 100 else "below"})
    return pd.DataFrame(rows)


def test_breadth_uses_only_closes_before_the_session():
    up = [100, 101, 102, 103, 104, 105]
    f = _feats({"A": up, "B": up})
    b = mood.breadth(f, CAL[:6], 1).set_index("date")
    assert np.isnan(b.loc[CAL[0], "adv_pct"])                # nothing known before the first session
    assert b.loc[CAL[2], "adv_pct"] == 1.0
    # a crash on session 5 must not show at session 5, only at session 6
    f2 = _feats({"A": up[:5] + [50], "B": up[:5] + [50]})
    b2 = mood.breadth(f2, CAL[:7], 1).set_index("date")
    assert b2.loc[CAL[5], "adv_pct"] == 1.0 and b2.loc[CAL[6], "adv_pct"] == 0.0
    assert b2.loc[CAL[5], "above_tc_pct"] == 1.0 and b2.loc[CAL[6], "above_tc_pct"] == 0.0


def test_score_thresholds_and_sign():
    x = pd.Series([0.02, -0.02, 0.001, np.nan])
    assert list(mood._score(x, 0.01, +1).fillna(9)) == [1, -1, 0, 9]
    assert list(mood._score(x, 0.01, -1).fillna(9)) == [-1, 1, 0, 9]


def _cfg(tmp_path, window=5, hold=5):
    return {"paths": {"market": str(tmp_path)},
            "levels": {"entry_window_days": window, "max_hold_days": hold},
            "events": {"decision_time": "08:30:00", "policy_events": ["rbi_mpc_decision", "fomc_statement"],
                       "policy_size": 0.5, "vix_high": 20, "vix_size": 0.5,
                       "unscheduled": {"fomc_statement": ["2024-01-08"]}}}


def test_results_block_needs_announcement_before_decision(tmp_path):
    (tmp_path / "corporate").mkdir()
    pd.DataFrame({"symbol": ["X", "Y", "Z"],
                  "results_date": ["2024-01-04", "2024-01-04", "2024-01-25"],
                  "meeting_announced_time": ["2023-12-20 17:00", "2024-01-01 12:00", "2023-12-20 17:00"]}
                 ).to_csv(tmp_path / "corporate/results_dates.csv", index=False)
    cfg = _cfg(tmp_path)
    cand = pd.DataFrame({"symbol": ["X", "Y", "Z"], "sess": [0, 0, 0], "date": [CAL[0]] * 3})
    blk = events.results_block(cand, cfg, CAL)
    # X: known, inside the 9-session window; Y: announced after 08:30 on the decision day; Z: outside the window
    assert list(blk) == [True, False, False]


def test_policy_window_skips_unscheduled(tmp_path):
    (tmp_path / "macro_events").mkdir()
    pd.DataFrame({"date": ["2024-01-08", "2024-01-17"], "event": ["fomc_statement", "rbi_mpc_decision"],
                  "first_india_session": ["2024-01-09", "2024-01-17"]}
                 ).to_csv(tmp_path / "macro_events/macro_events.csv", index=False)
    p = events.policy_days(_cfg(tmp_path), CAL)
    assert list(p) == [CAL.get_loc(pd.Timestamp("2024-01-17"))]
