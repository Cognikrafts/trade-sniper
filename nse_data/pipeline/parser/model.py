from __future__ import annotations
from dataclasses import dataclass, field
from datetime import date
from typing import Optional


@dataclass
class ParsedFiling:
    period_end: Optional[date]
    period_start: Optional[date] = None
    basis: Optional[str] = None            # consolidated / standalone
    symbol: Optional[str] = None
    fmt: Optional[str] = None              # indas / banking / nbfc / insurance ...
    values: dict = field(default_factory=dict)   # (concept, period_type) -> float; Q / YTD / FY / I
    parser: str = ""
    warnings: list = field(default_factory=list)
