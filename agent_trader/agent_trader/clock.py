"""IST clock. Everything that needs "now" takes a Clock, so tests control time exactly."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


class Clock:
    def now(self) -> datetime:
        return datetime.now(IST)

    def today(self) -> date:
        return self.now().date()


class FixedClock(Clock):
    """Test clock: set or advance explicitly."""

    def __init__(self, dt: datetime):
        self.dt = dt if dt.tzinfo else dt.replace(tzinfo=IST)

    def now(self) -> datetime:
        return self.dt

    def set(self, dt: datetime) -> None:
        self.dt = dt if dt.tzinfo else dt.replace(tzinfo=IST)

    def advance(self, **kw) -> None:
        self.dt += timedelta(**kw)


def hm(s: str) -> time:
    h, m = (int(x) for x in s.split(":"))
    return time(h, m)


def at(d: date, t: time) -> datetime:
    return datetime.combine(d, t, tzinfo=IST)


def iso(dt: datetime) -> str:
    return dt.astimezone(IST).isoformat(timespec="seconds")


def in_window(now: datetime, window: list[str] | tuple[str, str]) -> bool:
    start, end = hm(window[0]), hm(window[1])
    t = now.astimezone(IST).time()
    return start <= t <= end
