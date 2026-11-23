"""Per-company, per-quarter state machine. `plan` is a pure function (easy to test): given the
state and the clock, return the new status and when to next look for this company's results."""
from __future__ import annotations
from datetime import date, datetime, time, timedelta

from .config import DeadlineConfig, PollingConfig
from .timeutil import at, parse_hhmm


class S:
    PENDING = "PENDING"        # quarter open, no board-meeting notice yet
    SCHEDULED = "SCHEDULED"    # Reg 29 notice received -> meeting date known
    WATCHING = "WATCHING"      # meeting date passed, results not seen yet
    FILED = "FILED"            # filing detected, XBRL not parsed yet
    PARTIAL = "PARTIAL"        # standalone parsed, waiting for consolidated
    DONE = "DONE"              # parsed + validated (still watched for revisions)
    REVIEW = "NEEDS_REVIEW"    # validation errors -> human check
    OVERDUE = "OVERDUE"        # past SEBI deadline, nothing filed
    MISSED = "MISSED"          # long past deadline


WAITING = {S.PENDING, S.SCHEDULED, S.WATCHING, S.OVERDUE, S.MISSED}
POLLING = WAITING | {S.FILED, S.PARTIAL}


def next_baseline(now: datetime, pc: PollingConfig) -> datetime:
    times = sorted(parse_hhmm(x) for x in pc.baseline_sweep_times)
    for t in times:
        cand = at(now.date(), t)
        if cand > now:
            return cand
    return at(now.date() + timedelta(days=1), times[0])


MEETING_WATCH_DAYS = 2   # keep polling hourly this many days after a meeting (late upload / adjourned)


def _meeting_schedule(meeting_date: date, now: datetime, pc: PollingConfig) -> tuple[str, datetime]:
    """Polling around a known board-meeting date."""
    watch = timedelta(minutes=pc.watch_interval_min)
    day_start, day_end = parse_hhmm(pc.meeting_day_start), parse_hhmm(pc.meeting_day_end)
    start, end = at(meeting_date, day_start), at(meeting_date, day_end)
    if now < start:
        return S.SCHEDULED, start
    if now <= end:
        nxt = now + timedelta(minutes=pc.meeting_day_interval_min)
        return (S.SCHEDULED, nxt) if nxt <= end else (S.WATCHING, now + watch)
    if now.date() <= meeting_date + timedelta(days=MEETING_WATCH_DAYS):
        return S.WATCHING, now + watch
    return S.WATCHING, next_baseline(now, pc)


def meeting_is_live(meeting_date: date | None, today: date) -> bool:
    """Meeting still upcoming or within its post-meeting watch window."""
    return bool(meeting_date) and today <= meeting_date + timedelta(days=MEETING_WATCH_DAYS)


def plan(status: str, meeting_date: date | None, deadline: date, now: datetime, pc: PollingConfig,
         dc: DeadlineConfig, partial_since: datetime | None = None,
         expected_date: date | None = None, filed_since: datetime | None = None,
         filed_stalled: bool = False) -> tuple[str, datetime | None]:
    """`filed_stalled`: caller found no filing for this company that can still be parsed
    (all DEAD / PARSE_FAILED / for another period), so FILED should not wait any longer."""
    today = now.date()
    watch = timedelta(minutes=pc.watch_interval_min)

    if status == S.DONE:
        until = at(deadline + timedelta(days=pc.revision_watch_days), time(23, 59))
        return S.DONE, (next_baseline(now, pc) if now < until else None)
    if status == S.REVIEW:
        return S.REVIEW, next_baseline(now, pc)
    if status == S.PARTIAL:
        if partial_since and now >= partial_since + timedelta(hours=pc.partial_wait_hours):
            return S.DONE, next_baseline(now, pc)
        return S.PARTIAL, now + watch
    if status == S.FILED:
        timed_out = filed_since is not None and now >= filed_since + timedelta(hours=pc.filed_wait_hours)
        if not (filed_stalled or timed_out):
            return S.FILED, now + watch
        # Stalled: something was filed but nothing usable came of it. Fall back to the waiting
        # logic so deadlines (OVERDUE / MISSED) still apply; a new filing moves it back to FILED.
        return plan(S.WATCHING, meeting_date, deadline, now, pc, dc, expected_date=expected_date)

    # ---- still waiting for results ----
    late = None
    if today > deadline + timedelta(days=dc.missed_after_days):
        late = S.MISSED
    elif today > deadline:
        late = S.OVERDUE
    if late:
        if meeting_is_live(meeting_date, today):
            # Late filer with a (re)scheduled meeting: keep meeting-day fast polling.
            return late, _meeting_schedule(meeting_date, now, pc)[1]
        if late == S.MISSED:
            stop = deadline + timedelta(days=dc.give_up_after_days)
            return S.MISSED, (next_baseline(now, pc) if today <= stop else None)
        return S.OVERDUE, next_baseline(now, pc)

    if meeting_date:
        return _meeting_schedule(meeting_date, now, pc)

    # no notice seen: history-based estimate is a safety net for missed notices
    day_start, day_end = parse_hhmm(pc.meeting_day_start), parse_hhmm(pc.meeting_day_end)
    if expected_date and abs((today - expected_date).days) <= pc.expected_window_days \
            and day_start <= now.time() <= day_end:
        return S.PENDING, now + watch
    return S.PENDING, next_baseline(now, pc)
