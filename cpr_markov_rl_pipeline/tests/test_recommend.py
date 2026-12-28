import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from cprml import config as C
from cprml import recommend as R

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "steps"))
import morning_run as M  # noqa: E402

CFG = C.load(None, C.load(C.ROOT / "config" / "strategy_weekly.yaml"))


class Cal:
    """Weekdays, minus the given holidays."""
    def __init__(self, *off):
        self.off = {date.fromisoformat(d) for d in off}

    def is_trading_day(self, d):
        return d.weekday() < 5 and d not in self.off, ""


def ist(s):
    return datetime.fromisoformat(s).replace(tzinfo=R.IST)


# ---------------------------------------------------------------- which week the list is for
def test_list_is_for_today_until_the_closing_data_is_out():
    c = Cal()
    assert R.next_session(c, ist("2026-12-28T07:45")) == pd.Timestamp("2026-12-28")
    assert R.next_session(c, ist("2026-12-28T20:30")) == pd.Timestamp("2026-12-29")
    assert R.next_session(c, ist("2026-12-27T10:00")) == pd.Timestamp("2026-12-28")


def test_orders_go_in_on_the_first_session_of_the_week_also_after_a_monday_holiday():
    assert R.first_of_period(Cal(), pd.Timestamp("2026-12-30"), "weekly") == pd.Timestamp("2026-12-28")
    assert R.first_of_period(Cal("2027-03-22"), pd.Timestamp("2027-03-24"), "weekly") == pd.Timestamp("2027-03-23")


def test_ticks():
    t = [[250, 0.01], [1000, 0.05], [5000, 0.10], [1e12, 1.0]]
    assert R.to_tick([249.987, 250.0, 611.13, 1234.56, 9000.4], t).tolist() == [249.99, 250.0, 611.15, 1234.6, 9000.0]


# ---------------------------------------------------------------- the empty bar
def test_live_panel_uses_only_bars_before_the_session(monkeypatch):
    d = pd.bdate_range("2026-11-02", periods=40)
    p = pd.DataFrame({"date": d, "symbol": "A", "series": "EQ", "close": 100.0, "volume": 1, "value": 9e7,
                      "adj_factor": 1.0, "adj_open": 100.0, "adj_high": 101.0, "adj_low": 99.0, "adj_close": 100.0,
                      "ret": 0.0, "sess": range(40), "bar_gap": 1.0, "member": True, "sector": "X", "turnover_cr": 9.0,
                      "tradable": True})
    gone = p[p["sess"] < 20].assign(symbol="GONE")                       # stopped trading: gets no new bar
    monkeypatch.setattr(R.data, "members", lambda cfg: pd.DataFrame(
        {"symbol": ["A"], "from_date": [d[0]], "to_date": [pd.Timestamp("2100-01-01")]}))
    q = pd.concat([p, gone], ignore_index=True)
    a = R.live_panel(CFG, q, d[30])
    q.loc[(q["symbol"] == "A") & (q["sess"] >= 30), ["adj_high", "adj_close", "value"]] = 999.0
    b = R.live_panel(CFG, q, d[30])
    pd.testing.assert_frame_equal(a, b)                                  # later bars change nothing
    row = a[a["date"] == d[30]]
    assert row["symbol"].tolist() == ["A"] and row["sess"].iloc[0] == 30 and row["tradable"].iloc[0]
    assert np.isnan(row["adj_close"].iloc[0]) and row["turnover_cr"].iloc[0] == pytest.approx(9.0)


# ---------------------------------------------------------------- paper log
DAYS = pd.bdate_range("2026-12-28", periods=12)


def plan(**kw):
    return pd.DataFrame([{"date": "2026-12-28", "rank": 1, "symbol": "A", "entry": 100.0, "sl": 98.0, "t1": 104.0,
                          "t2": 106.0, "qty": 2000, "size_mult": 1.0, "late": False, **kw}])


def bars(ohlc, factor_before=1.0):
    rows = [("2026-12-24", 100, 100, 100, 100, factor_before)] + [
        (d, *x, x[4] if len(x) > 4 else 1.0) for d, x in zip(DAYS, ohlc)]
    r = pd.DataFrame([x[:6] if len(x) == 6 else (*x[:5], x[-1]) for x in rows],
                     columns=["date", "adj_open", "adj_high", "adj_low", "adj_close", "adj_factor"])
    return r.assign(date=pd.to_datetime(r["date"]), symbol="A")


def state(ohlc, **kw):
    px = bars(ohlc, **kw)
    return R.outcomes(plan(), CFG, px, pd.DatetimeIndex(px["date"])).iloc[0]


def test_paper_states():
    quiet = (101, 101.5, 100.5, 101)
    assert state([])["state"] == "waiting"
    assert state([quiet])["state"] == "waiting"
    assert state([quiet] * 5)["state"].startswith("expired")
    assert state([(97, 99, 96, 98)])["state"].startswith("cancelled")
    o = state([(101, 101, 99.5, 101)])
    assert o["state"] == "open" and np.isnan(o["R_net"]) and o["open_R"] == pytest.approx(0.5)


def test_paper_exits():
    w = state([(101, 101, 99.5, 101), (101, 105, 101, 104)])
    assert (w["state"], w["exit_reason"], w["closed_on"]) == ("closed", "t1", "2026-12-29") and 1.5 < w["R_net"] < 2
    x = state([(101, 101, 99.5, 101), (99, 99, 97, 97.5)])
    assert x["exit_reason"] == "sl" and x["R_net"] < -1                   # costs come on top of the 1R
    t = state([(101, 101, 99.5, 101)] * 5)
    assert t["exit_reason"] == "time" and t["closed_on"] == str(DAYS[4].date())


def test_a_split_after_the_list_rescales_the_levels():
    half = [tuple(v / 2 for v in b) for b in [(101, 101, 99.5, 101), (101, 105, 101, 104)]]
    a, b = state([(101, 101, 99.5, 101), (101, 105, 101, 104)]), state(half, factor_before=0.5)
    assert b["exit_reason"] == "t1" and b["R_net"] == pytest.approx(a["R_net"]) and b["exit_price"] == a["exit_price"]


def test_late_lists_stay_out_of_the_score():
    lg = pd.DataFrame({"state": ["closed", "closed"], "late_list": [False, True], "R_net": [-1.0, 9.0], "pnl_rs": [-1e4, 9e4]})
    assert R.paper_score(lg).startswith("1 closed: 0% won, average -1.00R")


# ---------------------------------------------------------------- freezing, and bad data
@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "ROOT", C.ROOT)
    monkeypatch.setattr(R, "nse_calendar", lambda: type("K", (Cal,), {
        "previous_trading_day": lambda s, d: max(x.date() for x in pd.bdate_range(d - timedelta(days=7), d - timedelta(days=1)))})())
    past = pd.bdate_range("2026-11-02", "2026-12-25")
    monkeypatch.setattr(R.data, "calendar", lambda cfg: past)
    monkeypatch.setattr(R, "paper_log", lambda cfg, root: pd.DataFrame(columns=["list_date", "symbol", "late_list", "state", "R_net", "pnl_rs"]))
    made = []

    def fake(cfg, rc, D, sessions):
        made.append(D)
        return pd.DataFrame({"passes": [False], "pick": [0], "mood": [0.0], "mood_class": ["neutral"]})
    monkeypatch.setattr(R, "score", fake)
    monkeypatch.setattr(R, "as_list", lambda *a: pd.DataFrame({"rank": [0], "symbol": ["A"], "entry": [1.0], "sl": [0.9],
                                                               "t1": [1.2], "p_t1": [0.3], "ev_R": [-0.1], "reason": ["x"]}))
    rc = {"overlay": "config/strategy_weekly.yaml", "out_dir": str(tmp_path), "freeze_time": "09:15", "rules": {},
          "mood_action": "none"}
    return rc, tmp_path, made


def test_a_list_is_remade_before_the_open_and_frozen_after(live):
    rc, root, made = live
    assert R.run(ist("2026-12-27T12:00"), rc) == 0 and R.run(ist("2026-12-28T07:50"), rc) == 0
    assert len(made) == 2
    assert R.run(ist("2026-12-28T10:00"), rc) == 0 and R.run(ist("2026-12-30T07:50"), rc) == 0
    assert len(made) == 2 and not json.loads((root / "2026-12-28/meta.json").read_text())["late"]


def test_a_missed_monday_gives_a_late_list_from_the_same_data(live):
    rc, root, made = live
    assert R.run(ist("2026-12-30T07:50"), rc) == 0
    m = json.loads((root / "2026-12-28/meta.json").read_text())
    assert made == [pd.Timestamp("2026-12-28")] and m["late"] and m["prices_to"] == "2026-12-25"


def test_no_list_from_stale_data(live):
    rc, root, made = live
    assert R.run(ist("2026-12-28T07:50"), rc, "data not ready: prices") == 1
    assert "NOT MADE" in (root / "cpr_latest.md").read_text()
    assert R.run(ist("2027-01-04T07:50"), rc) == 1 and not made            # Friday 1 Jan's prices are missing


# ---------------------------------------------------------------- waiting for the watchlist
def waiting(runs, times):
    it, clock, slept = iter(runs), iter(times), []
    wl = type("W", (), {"error": None})()
    M_read, M.read_run = M.read_run, lambda *a: next(it)
    now = {"t": next(clock)}

    def sleep(s):
        slept.append(s)
        now["t"] = next(clock)
    try:
        return M.wait_for_watchlist(wl, date(2026, 12, 24), ist("2026-12-28T08:05"), 20, Path("x"), lambda: now["t"], sleep), slept
    finally:
        M.read_run = M_read


def test_waits_for_todays_finish_only():
    old = {"result": "ok", "finished_at": "2026-12-24T07:33:43"}
    done = {"result": "ok", "finished_at": "2026-12-28T07:39:29"}
    msg, slept = waiting([[old], [{"started_at": "2026-12-28T07:00:15"}], [old, done]],
                         [ist("2026-12-28T07:38"), ist("2026-12-28T07:39"), ist("2026-12-28T07:40")])
    assert msg == "watchlist finished (ok)" and len(slept) == 2


def test_goes_on_after_the_deadline():
    msg, slept = waiting([[], []], [ist("2026-12-28T08:04:50"), ist("2026-12-28T08:05:10")])
    assert "not finished by 08:05" in msg and len(slept) == 1


def test_results_rows_are_found_by_position_so_the_list_must_be_renumbered(tmp_path, monkeypatch):
    """events.results_block marks rows by number: the live list is a slice of a longer table and once crashed here."""
    from cprml import events
    (tmp_path / "corporate").mkdir()
    pd.DataFrame({"symbol": ["B"], "results_date": ["2026-12-30"], "meeting_announced_time": ["2026-12-20 18:00"]}).to_csv(
        tmp_path / "corporate/results_dates.csv", index=False)
    monkeypatch.setattr(events.C, "path", lambda cfg, k: tmp_path)
    d = pd.DataFrame({"symbol": ["A", "B"], "sess": [0, 0], "date": DAYS[0]}, index=[7000, 7001])
    assert events.results_block(d.reset_index(drop=True), CFG, DAYS).tolist() == [False, True]
    with pytest.raises(IndexError):
        events.results_block(d, CFG, DAYS)


def test_an_announced_meeting_blocks_before_its_results_are_filed(tmp_path, monkeypatch):
    (tmp_path / "corporate").mkdir()
    pd.DataFrame({"symbol": ["TCS", "WEEKEND", "LATER", "TOLD_LATE"],
                  "meeting_date": ["2027-01-12", "2027-01-09", "2027-02-01", "2027-01-13"],
                  "announced": ["2026-12-24 18:00", "2026-12-24 18:00", "2026-12-24 18:00", "2027-01-11 10:00"]}).to_csv(
        tmp_path / "corporate/results_meetings.csv", index=False)
    monkeypatch.setattr(R.C, "path", lambda cfg, k: tmp_path)
    fri, mon, end = pd.Timestamp("2027-01-08"), pd.Timestamp("2027-01-11"), pd.Timestamp("2027-01-22")
    assert R.pending_results(CFG, fri, mon, end) == {"TCS", "WEEKEND"}
