"""IST time, quarter arithmetic, SEBI deadlines and the NSE trading calendar."""
from __future__ import annotations
import calendar as _cal
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
PRE_OPEN = time(9, 0)
MARKET_OPEN = time(9, 15)


def now_ist() -> datetime:
    return datetime.now(IST)


def to_ist(dt: datetime) -> datetime:
    return dt.replace(tzinfo=IST) if dt.tzinfo is None else dt.astimezone(IST)


def parse_hhmm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


def at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=IST)


def _last_day(y: int, m: int) -> int:
    return _cal.monthrange(y, m)[1]


def quarter_end_on_or_before(d: date) -> date:
    y, qm = d.year, ((d.month - 1) // 3) * 3 + 3
    qe = date(y, qm, _last_day(y, qm))
    if qe > d:
        qm -= 3
        if qm == 0:
            qm, y = 12, y - 1
        qe = date(y, qm, _last_day(y, qm))
    return qe


def previous_quarter_end(qe: date) -> date:
    return quarter_end_on_or_before(date(qe.year, qe.month, 1) - timedelta(days=1))


def quarter_end_for_meeting(meeting_date: date) -> date:
    """A results board meeting approves the last quarter that ended *before* the meeting."""
    return quarter_end_on_or_before(meeting_date - timedelta(days=1))


def is_annual(qe: date, fy_end_month: int = 3) -> bool:
    return qe.month == fy_end_month


def results_deadline(qe: date, quarterly_days: int = 45, annual_days: int = 60,
                     fy_end_month: int = 3) -> date:
    return qe + timedelta(days=annual_days if is_annual(qe, fy_end_month) else quarterly_days)


def fiscal_quarter(qe: date, fy_end_month: int = 3) -> int:
    return ((qe.month - fy_end_month - 1) % 12) // 3 + 1


def fiscal_label(qe: date, fy_end_month: int = 3) -> str:
    fy = qe.year + (1 if qe.month > fy_end_month else 0)
    return f"Q{fiscal_quarter(qe, fy_end_month)}FY{fy % 100:02d}"


def active_period_ends(today: date, annual_days: int = 60, missed_after: int = 15) -> list[date]:
    """Quarter(s) whose results season is still open on `today`."""
    qe = quarter_end_on_or_before(today)
    out = [qe]
    prev = previous_quarter_end(qe)
    if today <= prev + timedelta(days=annual_days + missed_after):
        out.append(prev)
    return out


class TradingCalendar:
    def __init__(self, holidays=()):
        self.holidays = set(holidays)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays

    def next_trading_day(self, d: date) -> date:
        d += timedelta(days=1)
        while not self.is_trading_day(d):
            d += timedelta(days=1)
        return d

    def usable_from(self, available_at: datetime) -> datetime:
        """Conservative point-in-time rule: data is tradable at the first market open after
        release (same-day open only if released before the 09:00 pre-open)."""
        a = to_ist(available_at)
        if self.is_trading_day(a.date()) and a.time() < PRE_OPEN:
            return at(a.date(), MARKET_OPEN)
        return at(self.next_trading_day(a.date()), MARKET_OPEN)
