from datetime import date, datetime
from pipeline.timeutil import (IST, TradingCalendar, active_period_ends, fiscal_label, quarter_end_for_meeting,
                               quarter_end_on_or_before, results_deadline)


def test_quarter_math():
    assert quarter_end_on_or_before(date(2026, 11, 11)) == date(2026, 9, 30)
    assert quarter_end_on_or_before(date(2026, 9, 30)) == date(2026, 9, 30)
    assert quarter_end_on_or_before(date(2027, 1, 5)) == date(2026, 12, 31)
    assert quarter_end_for_meeting(date(2026, 10, 1)) == date(2026, 9, 30)
    assert quarter_end_for_meeting(date(2026, 9, 30)) == date(2026, 6, 30)


def test_labels_and_deadlines():
    assert fiscal_label(date(2026, 9, 30)) == "Q2FY27"
    assert fiscal_label(date(2027, 3, 31)) == "Q4FY27"
    assert fiscal_label(date(2026, 12, 31), fy_end_month=12) == "Q4FY26"
    assert results_deadline(date(2026, 9, 30)) == date(2026, 11, 14)
    assert results_deadline(date(2027, 3, 31)) == date(2027, 5, 30)
    assert results_deadline(date(2026, 12, 31), fy_end_month=12) == date(2027, 3, 1)


def test_active_periods():
    assert active_period_ends(date(2026, 11, 11)) == [date(2026, 9, 30)]
    assert active_period_ends(date(2026, 6, 10)) == [date(2026, 3, 31)]     # Q4 season still open
    assert active_period_ends(date(2026, 7, 2)) == [date(2026, 6, 30)]


def test_usable_from():
    cal = TradingCalendar(holidays={date(2026, 11, 9)})
    fri_evening = datetime(2026, 11, 6, 17, 45, tzinfo=IST)
    assert cal.usable_from(fri_evening) == datetime(2026, 11, 10, 9, 15, tzinfo=IST)   # skips weekend + holiday
    early = datetime(2026, 11, 11, 8, 0, tzinfo=IST)
    assert cal.usable_from(early) == datetime(2026, 11, 11, 9, 15, tzinfo=IST)
    intraday = datetime(2026, 11, 11, 13, 0, tzinfo=IST)
    assert cal.usable_from(intraday) == datetime(2026, 11, 12, 9, 15, tzinfo=IST)
