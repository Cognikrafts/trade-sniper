"""Point-in-time fact snapshot helpers shared by scores.py and metrics.py: fiscal-year-aware
quarterly / YTD / trailing-twelve-month (TTM) flow assembly, and None-safe arithmetic.

A snapshot is a dict {(basis, period_end, concept, period_type): value} holding the latest
version of every fact known at one moment. Period types: Q, YTD, FY (flows) and I (instant).
"""
from __future__ import annotations

import calendar
from datetime import date

from .timeutil import previous_quarter_end


# ------------------------------------------------------------------ None-safe arithmetic
def _div(a, b):
    return None if a is None or b is None or b == 0 else a / b


def _sub(a, b):
    return None if a is None or b is None else a - b


def _sum_known(*xs):
    """Sum of the parts that are present; None if none is present."""
    known = [x for x in xs if x is not None]
    return sum(known) if known else None


def _gt(a, b):
    return None if a is None or b is None else a > b


def _r(x, nd=4):
    return None if x is None else round(float(x), nd)


# ------------------------------------------------------------------ fiscal calendar
def shift_years(pe: date, n: int) -> date:
    y = pe.year + n
    return date(y, pe.month, calendar.monthrange(y, pe.month)[1])


def last_fy_end_before(pe: date, fy_end_month: int) -> date:
    q = previous_quarter_end(pe)
    while q.month != fy_end_month:
        q = previous_quarter_end(q)
    return q


def first_fiscal_quarter_month(fy_end_month: int) -> int:
    return fy_end_month % 12 + 3


# ------------------------------------------------------------------ the view
class View:
    """Facts of one company on one basis, as known at one time."""

    def __init__(self, snap: dict, basis: str, fy_end_month: int = 3):
        self.snap, self.basis, self.fyem = snap, basis, fy_end_month

    def v(self, concept, pe, *ptypes):
        for p in ptypes:
            x = self.snap.get((self.basis, pe, concept, p))
            if x is not None:
                return x
        return None

    def instant(self, concept, pe):
        return self.v(concept, pe, "I")

    def cum(self, concept, pe):
        """Fiscal year-to-date value ending at `pe`."""
        if pe.month == self.fyem:
            return self.v(concept, pe, "FY")
        if pe.month == first_fiscal_quarter_month(self.fyem):
            return self.v(concept, pe, "Q")
        return self.v(concept, pe, "YTD")

    def quarter(self, concept, q):
        """Three-month value for the quarter ending `q`: reported, or derived as
        YTD(q) - YTD(previous quarter) (e.g. Q4 = FY - 9M YTD)."""
        x = self.v(concept, q, "Q")
        if x is not None or q.month == first_fiscal_quarter_month(self.fyem):
            return x
        return _sub(self.cum(concept, q), self.cum(concept, previous_quarter_end(q)))

    def ttm(self, concept, pe):
        """Trailing twelve months ending `pe`:
        year end -> FY; otherwise YTD now + last FY - YTD a year ago; fallback: 4 quarters."""
        if pe.month == self.fyem:
            x = self.v(concept, pe, "FY")
            if x is not None:
                return x
        else:
            cur, prior = self.cum(concept, pe), self.cum(concept, shift_years(pe, -1))
            fy = self.v(concept, last_fy_end_before(pe, self.fyem), "FY")
            if cur is not None and prior is not None and fy is not None:
                return cur + fy - prior
        total, q = 0.0, pe
        for _ in range(4):
            x = self.quarter(concept, q)
            if x is None:
                return None
            total += x
            q = previous_quarter_end(q)
        return total

    def has_balance_sheet(self, pe) -> bool:
        return self.instant("total_assets", pe) is not None

    def balance_sheet_date(self, pe, max_days: int = 190):
        """Latest period end on or before `pe` (within `max_days`) that has a balance sheet.
        Indian results include one only in Sep and Mar, so Jun/Dec use the previous one."""
        q = pe
        while (pe - q).days <= max_days:
            if self.has_balance_sheet(q):
                return q
            q = previous_quarter_end(q)
        return None
