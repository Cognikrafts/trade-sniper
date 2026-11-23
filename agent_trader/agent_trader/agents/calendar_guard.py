"""A2 Calendar guard - Rulebook Step 0a-0c.

Holidays come from one source: Terraform `nse_holidays` -> /etc/trade-sniper/holidays.csv
(columns date,description). Special sessions (Muhurat, special Saturday) are listed with a
description containing "special" or "muhurat": the strategy stands by on those days.
"""
from __future__ import annotations

import csv
import os
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass
class DayStatus:
    trading: bool
    reason: str          # "" when trading


class TradingCalendar:
    def __init__(self, holidays: set[date] | None = None, special: set[date] | None = None):
        self.holidays = set(holidays or ())
        self.special = set(special or ())

    @classmethod
    def from_csv(cls, path: str) -> TradingCalendar:
        hol, spec = set(), set()
        if path and os.path.exists(path):
            with open(path, encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    d = (r.get("date") or "").strip()
                    if not d:
                        continue
                    desc = (r.get("description") or "").lower()
                    (spec if ("special" in desc or "muhurat" in desc) else hol).add(date.fromisoformat(d))
        return cls(hol, spec)

    def has_year(self, year: int) -> bool:
        return any(d.year == year for d in self.holidays)

    def is_trading_day(self, d: date) -> bool:
        return d.weekday() < 5 and d not in self.holidays and d not in self.special

    def status(self, d: date) -> DayStatus:
        if not self.has_year(d.year):
            return DayStatus(False, f"Holiday calendar missing for {d.year} - no run")          # 0a
        if d in self.special:
            return DayStatus(False, "Special session - standby")                                # 0c
        if d.weekday() >= 5:
            return DayStatus(False, f"{d:%A} - market closed")                                  # 0b
        if d in self.holidays:
            return DayStatus(False, "NSE trading holiday - market closed")                      # 0b
        return DayStatus(True, "")

    def prev_trading_day(self, d: date) -> date:
        d -= timedelta(days=1)
        while not self.is_trading_day(d):
            d -= timedelta(days=1)
        return d

    def next_trading_day(self, d: date) -> date:
        d += timedelta(days=1)
        while not self.is_trading_day(d):
            d += timedelta(days=1)
        return d

    def add_trading_days(self, d: date, n: int) -> date:
        step = self.next_trading_day if n >= 0 else self.prev_trading_day
        for _ in range(abs(n)):
            d = step(d)
        return d

    def trading_days_between(self, a: date, b: date) -> int:
        """Trading days in (a, b] (negative if b < a)."""
        if b < a:
            return -self.trading_days_between(b, a)
        n, d = 0, a
        while d < b:
            d += timedelta(days=1)
            if self.is_trading_day(d):
                n += 1
        return n
