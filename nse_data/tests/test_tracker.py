from datetime import date, datetime
from pipeline.config import DeadlineConfig, PollingConfig
from pipeline.timeutil import IST
from pipeline.tracker import S, plan

pc, dc = PollingConfig(), DeadlineConfig()
DL = date(2026, 11, 14)


def t(*a):
    return datetime(*a, tzinfo=IST)


def test_scheduled_before_meeting_waits_until_meeting_day():
    st, nxt = plan(S.SCHEDULED, date(2026, 11, 6), DL, t(2026, 11, 4, 8), pc, dc)
    assert st == S.SCHEDULED and nxt == t(2026, 11, 6, 9, 0)


def test_meeting_day_fast_polling():
    st, nxt = plan(S.SCHEDULED, date(2026, 11, 6), DL, t(2026, 11, 6, 13, 0), pc, dc)
    assert st == S.SCHEDULED and nxt == t(2026, 11, 6, 13, 10)


def test_meeting_passed_goes_watching():
    st, nxt = plan(S.SCHEDULED, date(2026, 11, 6), DL, t(2026, 11, 7, 10, 0), pc, dc)
    assert st == S.WATCHING and nxt == t(2026, 11, 7, 11, 0)


def test_overdue_and_missed():
    assert plan(S.PENDING, None, DL, t(2026, 11, 15, 8), pc, dc)[0] == S.OVERDUE
    assert plan(S.OVERDUE, None, DL, t(2026, 11, 30, 8), pc, dc)[0] == S.MISSED
    assert plan(S.MISSED, None, DL, t(2027, 2, 1, 8), pc, dc) == (S.MISSED, None)


def test_done_watches_for_revisions_then_stops():
    st, nxt = plan(S.DONE, None, DL, t(2026, 11, 20, 9), pc, dc)
    assert st == S.DONE and nxt == t(2026, 11, 20, 23, 30)
    assert plan(S.DONE, None, DL, t(2027, 1, 1, 9), pc, dc) == (S.DONE, None)


def test_partial_becomes_done_after_wait():
    since = t(2026, 11, 6, 18)
    assert plan(S.PARTIAL, None, DL, t(2026, 11, 7, 9), pc, dc, since)[0] == S.PARTIAL
    assert plan(S.PARTIAL, None, DL, t(2026, 11, 8, 19), pc, dc, since)[0] == S.DONE


def test_history_estimate_safety_net():
    st, nxt = plan(S.PENDING, None, DL, t(2026, 11, 5, 14), pc, dc, expected_date=date(2026, 11, 6))
    assert st == S.PENDING and nxt == t(2026, 11, 5, 15)
