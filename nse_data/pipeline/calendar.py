"""Earnings calendar: Reg 29 board-meeting notices + history-based estimates + SEBI deadlines."""
from __future__ import annotations
import re
import statistics
from datetime import date, datetime, timedelta

from .timeutil import quarter_end_for_meeting, results_deadline
from .tracker import S, WAITING

RESULTS_RE = re.compile(r"financial\s*results|quarterly\s*results|audited|un-?audited|results", re.I)


def expected_date(store, symbol: str, qe: date) -> date | None:
    lags = store.historical_lags(symbol, qe.month)
    return qe + timedelta(days=int(statistics.median(lags))) if lags else None


def ensure_event(store, cfg, symbol: str, qe: date, now: datetime):
    ev = store.get_event(symbol, qe)
    if ev is None:
        comp = store.company(symbol)
        fy_end = comp["fy_end_month"] if comp else 3
        dl = results_deadline(qe, cfg.deadlines.quarterly_days, cfg.deadlines.annual_days, fy_end)
        store.create_event(symbol, qe, dl, S.PENDING, now, expected_date(store, symbol, qe), now)
        ev = store.get_event(symbol, qe)
    return ev


def apply_board_meetings(store, alerts, cfg, meetings, now: datetime) -> int:
    applied = 0
    for m in meetings:
        if m.purpose and not RESULTS_RE.search(m.purpose):
            continue                      # dividend / fund-raise-only meetings
        if store.company(m.symbol) is None:
            continue
        qe = quarter_end_for_meeting(m.meeting_date)
        ev = ensure_event(store, cfg, m.symbol, qe, now)
        if ev["status"] not in WAITING and ev["status"] != S.FILED:
            continue                      # results already in (DONE / PARTIAL / NEEDS_REVIEW)
        old = ev["meeting_date"]
        if old == m.meeting_date.isoformat():
            continue
        if old:
            alerts.emit("INFO", "RESCHEDULED", f"Board meeting moved {old} -> {m.meeting_date}",
                        m.symbol, qe, now=now)
        upd = {"meeting_date": m.meeting_date, "last_change": now}
        if ev["status"] != S.FILED:       # FILED keeps its status; the meeting date still matters
            upd["status"] = S.SCHEDULED   # if the filing later stalls
        store.update_event(m.symbol, qe, **upd)
        applied += 1
    return applied
