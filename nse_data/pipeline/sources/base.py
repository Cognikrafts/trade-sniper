"""Source-independent data contracts. Every exchange adapter returns these."""
from __future__ import annotations
import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional


@dataclass(frozen=True)
class BoardMeeting:
    symbol: str
    meeting_date: date
    purpose: str
    source: str
    announced_at: Optional[datetime] = None


@dataclass
class FilingRef:
    """Pointer to a results filing. Listing metadata is only a hint; the XBRL document is the truth."""
    source: str
    symbol: str
    filed_at: datetime
    xbrl_url: Optional[str] = None
    pdf_url: Optional[str] = None
    period_end: Optional[date] = None
    basis: Optional[str] = None            # consolidated / standalone / None (parser decides)
    is_revision: bool = False
    source_filing_id: Optional[str] = None
    filed_at_estimated: bool = False       # True -> listing had no timestamp; discovery time used
    meta: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        ident = self.source_filing_id or self.xbrl_url or self.pdf_url or self.filed_at.isoformat()
        return hashlib.sha1(f"{self.source}|{self.symbol}|{ident}".encode()).hexdigest()


class Source(ABC):
    name = "base"

    @abstractmethod
    def board_meetings(self, from_d: date, to_d: date) -> list[BoardMeeting]: ...

    @abstractmethod
    def result_filings(self, from_d: date, to_d: date) -> list[FilingRef]: ...

    @abstractmethod
    def download(self, url: str) -> bytes: ...
