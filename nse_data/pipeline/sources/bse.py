"""BSE adapter: an independent detection channel and fallback when NSE is down.

BSE result announcements give a timestamp + PDF; XBRL still comes from NSE, so BSE-only filings
are stored as AWAITING_XBRL and marked SUPERSEDED once the NSE XBRL is parsed.
!! VERIFY endpoint/params/fields in DevTools on bseindia.com > Corporate Announcements.
"""
from __future__ import annotations
import re
from datetime import date
from typing import Callable

from ..config import HttpConfig
from ..http import RobustSession
from ..schema_guard import records_from, resolve_fields
from ._util import clean_url, parse_dt
from .base import BoardMeeting, FilingRef, Source

ENDPOINTS = {
    "announcements": "https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w",   # VERIFY
    "attachment_base": "https://www.bseindia.com/xml-data/corpfiling/AttachLive/",          # VERIFY
}
FIELDS = {
    "required": {"scrip": ["SCRIP_CD", "scrip_cd"], "dt": ["NEWS_DT", "DissemDT", "DT_TM"]},
    "optional": {"attachment": ["ATTACHMENTNAME"], "subject": ["NEWSSUB", "HEADLINE", "SUBCATNAME"],
                 "id": ["NEWSID", "NEWS_ID"]},
}
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
}
RESULT_RE = re.compile(r"financial\s*results|quarterly\s*results|audited|un-?audited", re.I)


class BSESource(Source):
    name = "bse"

    def __init__(self, http_cfg: HttpConfig, resolve_symbol: Callable[[str], str | None],
                 session: RobustSession | None = None, max_pages: int = 50):
        self.http = session or RobustSession("bse", HEADERS, http_cfg)
        self.resolve_symbol, self.max_pages = resolve_symbol, max_pages

    def board_meetings(self, from_d: date, to_d: date) -> list[BoardMeeting]:
        return []   # NSE board-meeting feed is primary; add a BSE calendar here if needed

    def result_filings(self, from_d: date, to_d: date) -> list[FilingRef]:
        out = []
        for page in range(1, self.max_pages + 1):
            params = {"pageno": page, "strCat": "Result", "strPrevDate": from_d.strftime("%Y%m%d"),
                      "strScrip": "", "strSearch": "P", "strToDate": to_d.strftime("%Y%m%d"),
                      "strType": "C", "subcategory": "-1"}
            recs = records_from(self.http.get(ENDPOINTS["announcements"], params=params))
            if not recs:
                break
            f = resolve_fields("bse.announcements", recs, **FIELDS)
            for r in recs:
                subj = str(r.get(f["subject"]) or "") if f.get("subject") else ""
                if subj and not RESULT_RE.search(subj):
                    continue
                sym = self.resolve_symbol(str(r.get(f["scrip"])).strip())
                filed = parse_dt(r.get(f["dt"]))
                if not sym or not filed:
                    continue
                att = r.get(f["attachment"]) if f.get("attachment") else None
                out.append(FilingRef(source=self.name, symbol=sym, filed_at=filed,
                                     pdf_url=clean_url(ENDPOINTS["attachment_base"] + att) if att else None,
                                     source_filing_id=str(r.get(f["id"])) if f.get("id") else None,
                                     meta={"subject": subj}))
        return out

    def download(self, url: str) -> bytes:
        return self.http.get(url, expect="bytes")
