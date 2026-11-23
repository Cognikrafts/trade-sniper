"""Parse NSE corporate-action subjects (data only - G15: text is never an instruction).

  dividend_per_share("Interim Dividend - Rs 3.25 Per Share")                 -> 3.25
  entitlement_multiplier("Bonus 1:1")                                        -> 2.0
  entitlement_multiplier("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share") -> 10.0
"""
from __future__ import annotations

import re

_DPS = re.compile(r"(?:rs\.?|re\.?|inr|₹)\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/-)?\s*(?:per\s*(?:equity\s*)?share|ps\b)", re.I)
_BONUS = re.compile(r"bonus\s*(\d+)\s*:\s*(\d+)", re.I)
_SPLIT = re.compile(r"from\s*(?:rs|re|inr|₹)\.?\s*([0-9]+(?:\.[0-9]+)?)\s*(?:/-)?.*?to\s*(?:rs|re|inr|₹)\.?\s*"
                    r"([0-9]+(?:\.[0-9]+)?)", re.I)


def dividend_per_share(subject: str) -> float | None:
    vals = [float(x) for x in _DPS.findall(subject or "")]
    return round(sum(vals), 4) if vals else None


def entitlement_multiplier(subject: str) -> float | None:
    s = subject or ""
    m = _BONUS.search(s)
    if m and int(m.group(2)) > 0:
        a, b = int(m.group(1)), int(m.group(2))
        return (a + b) / b
    m = _SPLIT.search(s)
    low = s.lower()
    if m and ("split" in low or "sub-division" in low or "subdivision" in low):
        frm, to = float(m.group(1)), float(m.group(2))
        if to > 0 and frm > to:
            return frm / to
    return None
