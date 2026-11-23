"""NSE adapter.

!! NSE has no official public API. The endpoints/params/fields below are what the NSE website
!! uses at the time of writing. VERIFY them in your browser (DevTools > Network) on the
!! "Integrated Filing - Financials" and "Board Meetings" pages and edit ENDPOINTS/PARAMS/FIELDS.
!! SchemaDrift is raised (and alerted) if field names change, so breakage is loud, not silent.
"""
from __future__ import annotations
import logging
from datetime import date

from ..config import HttpConfig
from ..http import RobustSession
from ..schema_guard import records_from, resolve_fields
from ..timeutil import now_ist
from ._util import clean_url, day_chunks, norm_basis, parse_d, parse_dt
from .base import BoardMeeting, FilingRef, Source

log = logging.getLogger(__name__)

ARCHIVE_BASE = "https://nsearchives.nseindia.com"

ENDPOINTS = {
    "warmup": "https://www.nseindia.com/",
    "board_meetings": "https://www.nseindia.com/api/corporate-board-meetings",        # VERIFY
    "integrated_results": "https://www.nseindia.com/api/integrated-filing-results",   # VERIFY
}

PARAMS = {  # VERIFY parameter names/values in DevTools
    "board_meetings": lambda f, t: {"index": "equities",
                                    "from_date": f.strftime("%d-%m-%Y"), "to_date": t.strftime("%d-%m-%Y")},
    "integrated_results": lambda f, t: {"index": "equities", "type": "Integrated Filing- Financials",
                                        "from_date": f.strftime("%d-%m-%Y"), "to_date": t.strftime("%d-%m-%Y")},
}

FIELDS = {  # logical field -> candidate keys (first match wins). VERIFY and extend.
    "board_meetings": {
        "required": {"symbol": ["bm_symbol", "symbol"], "date": ["bm_date", "meetingDate", "date"]},
        "optional": {"purpose": ["bm_purpose", "purpose", "bm_desc"],
                     "desc": ["bm_desc", "desc", "description"],
                     "announced": ["bm_timestamp", "an_dt", "broadcastDate"]},
    },
    "integrated_results": {
        "required": {"symbol": ["symbol", "sm_symbol", "nseSymbol"],
                     "xbrl": ["xbrl", "xbrlFile", "xbrl_url", "xbrlUrl", "xbrlFileName"]},
        "optional": {"filed_at": ["broadcastDate", "submissionDate", "filingDate", "creation_Date",
                                  "systemDate", "date"],
                     "period_end": ["qe_Date", "toDate", "periodEnded", "period_end", "qeDate", "toDt"],
                     "basis": ["consolidated", "type_of_submission", "nature", "consolidatedFlag"],
                     "id": ["seq_Id", "seqId", "id", "filingId"],
                     "pdf": ["attachment", "pdf", "attchmntFile"],
                     "revision": ["revisionRemark", "isRevised", "revised", "filingStatus"]},
    },
}

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/",
}


class NSESource(Source):
    name = "nse"

    def __init__(self, http_cfg: HttpConfig, session: RobustSession | None = None):
        self.http = session or RobustSession("nse", HEADERS, http_cfg, warmup_url=ENDPOINTS["warmup"])

    def board_meetings(self, from_d: date, to_d: date) -> list[BoardMeeting]:
        payload = self.http.get(ENDPOINTS["board_meetings"], params=PARAMS["board_meetings"](from_d, to_d))
        recs = records_from(payload)
        f = resolve_fields("nse.board_meetings", recs, **FIELDS["board_meetings"])
        out = []
        for r in recs:
            sym = str(r.get(f["symbol"]) or "").strip().upper()
            md = parse_d(r.get(f["date"]))
            if not sym or not md:
                continue
            purpose = str(r.get(f["purpose"]) or "") if f.get("purpose") else ""
            # verified 2026-11-22: generic "Board Meeting Intimation" rows carry the real
            # purpose ("... to consider Financial Results") only in bm_desc
            desc = str(r.get(f["desc"]) or "") if f.get("desc") and f["desc"] != f.get("purpose") else ""
            if desc and "intimation" in purpose.lower():
                purpose = f"{purpose}: {desc}"
            announced = parse_dt(r.get(f["announced"])) if f.get("announced") else None
            out.append(BoardMeeting(sym, md, purpose, self.name, announced))
        return out

    def result_filings(self, from_d: date, to_d: date) -> list[FilingRef]:
        out = []
        for f_d, t_d in day_chunks(from_d, to_d, days=1):   # small windows -> no paging surprises
            payload = self.http.get(ENDPOINTS["integrated_results"], params=PARAMS["integrated_results"](f_d, t_d))
            recs = records_from(payload)
            f = resolve_fields("nse.integrated_results", recs, **FIELDS["integrated_results"])
            for r in recs:
                sym = str(r.get(f["symbol"]) or "").strip().upper()
                if not sym:
                    continue
                filed = parse_dt(r.get(f["filed_at"])) if f.get("filed_at") else None
                rev_raw = str(r.get(f["revision"]) or "").lower() if f.get("revision") else ""
                out.append(FilingRef(
                    source=self.name, symbol=sym, filed_at=filed or now_ist(),
                    filed_at_estimated=filed is None,
                    xbrl_url=clean_url(r.get(f["xbrl"]), ARCHIVE_BASE),
                    pdf_url=clean_url(r.get(f["pdf"]), ARCHIVE_BASE) if f.get("pdf") else None,
                    period_end=parse_d(r.get(f["period_end"])) if f.get("period_end") else None,
                    basis=norm_basis(r.get(f["basis"])) if f.get("basis") else None,
                    is_revision=("revis" in rev_raw) or rev_raw in ("true", "y", "yes"),
                    source_filing_id=str(r.get(f["id"])) if f.get("id") and r.get(f["id"]) else None,
                    meta={k: r.get(k) for k in list(r)[:30]},
                ))
        return out

    def download(self, url: str) -> bytes:
        return self.http.get(url, expect="bytes")
