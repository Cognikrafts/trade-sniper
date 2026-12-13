"""Pure date/time rules for the control bot, the off-VM monitor and the VM agent.
No Google/Telegram imports, stdlib only (the VM agent runs it with plain python3); unit-tested in
deploy/tests/test_rules.py. Ported from infra/function/rules.py.

One copy: deploy/vm/agent/rules.py. Terraform also packs it into the monitor function's zip.
Times are timezone-aware datetimes in the market timezone (IST).
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

MIN_LEAD = timedelta(minutes=2)  # an auto-stop must be at least this far ahead


def hm(s: str) -> time:
    h, m = s.strip().split(":")
    return time(int(h), int(m))


def fmt_hm(t: time | datetime) -> str:
    return t.strftime("%H:%M")


@dataclass(frozen=True)
class Config:
    market_open: time = time(9, 15)       # earliest /autostop time
    market_close: time = time(15, 30)     # latest /autostop time, end of /start window
    start_open: time = time(6, 0)         # /start allowed from here on trading days
    schedule_start: time = time(6, 45)    # instance-schedule start (forced session ends here)
    schedule_stop: time = time(17, 30)    # instance-schedule stop (Mon-Fri, holidays too)
    warn_minutes: int = 5
    force_hours: float = 2
    force_max_hours: float = 6
    holidays: frozenset = field(default_factory=frozenset)  # {"YYYY-MM-DD", ...}


# ------------------------------------------------------------------ calendar --
def is_trading_day(d: date, cfg: Config) -> bool:
    return d.weekday() < 5 and d.isoformat() not in cfg.holidays


def next_trading_day(d: date, cfg: Config) -> date:
    """First trading day strictly after d."""
    for i in range(1, 40):
        nd = d + timedelta(days=i)
        if is_trading_day(nd, cfg):
            return nd
    raise ValueError("no trading day in the next 40 days - check the holiday files")


def day_label(d: date, cfg: Config) -> str:
    if d.isoformat() in cfg.holidays:
        return "NSE holiday"
    if d.weekday() >= 5:
        return "weekend"
    return "trading day"


def parse_holiday_csv(text: str) -> set[str]:
    """NSE holiday CSV (as in market_data/reference/holidays/) -> {"YYYY-MM-DD", ...}.
    Same column rules as pipeline/trading_calendar.py: a date / Date / holiday_date column."""
    rows = list(csv.DictReader(io.StringIO(text or "")))
    if not rows:
        return set()
    cols = [c for c in rows[0].keys() if c]
    norm = {c: re.sub(r"[^a-z]", "", c.lower()) for c in cols}
    col = next((c for c in cols if norm[c] in ("date", "holidaydate", "tradingdate")), None) \
        or next((c for c in cols if norm[c].startswith("date")), None)
    out = set()
    for r in rows:
        s = (r.get(col) or "").strip() if col else ""
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y"):
            try:
                out.add(datetime.strptime(s, fmt).date().isoformat())
                break
            except ValueError:
                pass
    return out


def holidays_missing_for(year: int, cfg: Config) -> bool:
    return not any(h.startswith(f"{year}-") for h in cfg.holidays)


def at(d: date, t: time, tz) -> datetime:
    return datetime.combine(d, t, tzinfo=tz)


def fmt_when(target: datetime, now: datetime) -> str:
    if target.date() == now.date():
        return f"today {fmt_hm(target)}"
    if target.date() == now.date() + timedelta(days=1):
        return f"tomorrow ({target:%a %d %b}) {fmt_hm(target)}"
    return f"{target:%a %d %b} {fmt_hm(target)}"


# ---------------------------------------------------------------- commands --
_CMD_ALIASES = {"auto_stop": "autostop", "auto-stop": "autostop", "autostop": "autostop",
                "start": "start", "stop": "stop", "status": "status", "help": "help"}


def parse_command(text: str) -> tuple[str | None, str]:
    """'/autostop@MyBot 14:25' -> ('autostop', '14:25'). Unknown/plain text -> (None, text)."""
    text = (text or "").strip()
    if not text.startswith("/"):
        return None, text
    head, _, rest = text[1:].partition(" ")
    name = head.split("@", 1)[0].lower()
    return _CMD_ALIASES.get(name, name if name else None), rest.strip()


def parse_time(text: str) -> time | None:
    """Accepts 14:25, 14.25, 1425, 925, 2:25pm, 2:25 PM, 2pm. Rejects bare '14' (ambiguous)."""
    t = (text or "").strip().lower().replace(" ", "")
    m = re.fullmatch(r"(\d{3,4})", t)
    ampm = None
    if m:
        v = m.group(1)
        h, mi = int(v[:-2]), int(v[-2:])
    else:
        m = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?(am|pm|a\.m\.|p\.m\.)?", t)
        if not m or (m.group(2) is None and m.group(3) is None):
            return None
        h, mi, ampm = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ampm:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ampm.startswith("p") else 0)
    if not (0 <= h <= 23 and 0 <= mi <= 59):
        return None
    return time(h, mi)


# -------------------------------------------------------------------- start --
def start_decision(now: datetime, cfg: Config) -> str:
    """'ok' | 'no_market' (weekend/holiday) | 'closed' (trading day, outside start window)."""
    if not is_trading_day(now.date(), cfg):
        return "no_market"
    if cfg.start_open <= now.time().replace(second=0, microsecond=0) <= cfg.market_close:
        return "ok"
    return "closed"


def force_decision(now: datetime, cfg: Config) -> str:
    """'use_start' when a plain /start would work, else 'ok'."""
    return "use_start" if start_decision(now, cfg) == "ok" else "ok"


def force_times(now: datetime, cfg: Config) -> tuple[datetime, datetime]:
    base = now.replace(second=0, microsecond=0)
    return (base + timedelta(hours=cfg.force_hours),
            base + timedelta(hours=max(cfg.force_hours, cfg.force_max_hours)))


def force_extend(stop_at: datetime, max_at: datetime, hours: float = 1) -> datetime | None:
    if stop_at >= max_at:
        return None
    return min(stop_at + timedelta(hours=hours), max_at)


def force_superseded(started: datetime, now: datetime, cfg: Config) -> bool:
    """A forced (maintenance) session started before today's scheduled start on a trading
    day hands over to the normal day once that scheduled start time has passed."""
    if not is_trading_day(now.date(), cfg):
        return False
    sched = at(now.date(), cfg.schedule_start, now.tzinfo)
    return started < sched <= now


def force_hands_over(started: datetime, stop_at: datetime, cfg: Config) -> datetime | None:
    """If a maintenance session started before a trading day's scheduled start and would
    still be running then, return that hand-over time (the session's auto-stop never fires)."""
    d = started.date()
    if not is_trading_day(d, cfg):
        return None
    sched = at(d, cfg.schedule_start, started.tzinfo)
    return sched if started < sched <= stop_at else None


def next_scheduled_stop(now: datetime, cfg: Config) -> datetime:
    """The instance schedule stops Mon-Fri (holidays included) at schedule_stop."""
    for i in range(0, 8):
        d = now.date() + timedelta(days=i)
        cand = at(d, cfg.schedule_stop, now.tzinfo)
        if d.weekday() < 5 and cand > now:
            return cand
    raise ValueError("unreachable")


# ----------------------------------------------------------------- autostop --
def resolve_autostop(now: datetime, t: time, cfg: Config) -> tuple[datetime | None, str]:
    """Return (target, '') or (None, error). One-time; next trading day when today's
    session is over or today is not a trading day."""
    if t < cfg.market_open or t > cfg.market_close:
        side = "before market open" if t < cfg.market_open else "after market close"
        extra = (f" The scheduled stop at {fmt_hm(cfg.schedule_stop)} already covers that."
                 if t > cfg.market_close else "")
        return None, (f"⛔ {fmt_hm(t)} is {side}. Pick a time between "
                      f"{fmt_hm(cfg.market_open)} and {fmt_hm(cfg.market_close)}.{extra}")
    today = now.date()
    if is_trading_day(today, cfg) and now < at(today, cfg.market_close, now.tzinfo):
        target = at(today, t, now.tzinfo)
        if target - now < MIN_LEAD:
            return None, (f"⛔ {fmt_hm(t)} has already passed (or is less than 2 min away). "
                          "Use /stop to stop now.")
        return target, ""
    return at(next_trading_day(today, cfg), t, now.tzinfo), ""


def postpone(target: datetime, minutes: int, cfg: Config) -> datetime | None:
    """Move an auto-stop later, never past market_close. None if already at the limit."""
    limit = at(target.date(), cfg.market_close, target.tzinfo)
    new = min(target + timedelta(minutes=minutes), limit)
    return new if new > target else None


def quick_choices(now: datetime, cfg: Config) -> list[tuple[str, datetime]]:
    """Buttons for the /autostop menu: (label, target)."""
    out: list[tuple[str, datetime]] = []
    seen = set()
    base = now.replace(second=0, microsecond=0)
    for label, cand in (("+30 min", base + timedelta(minutes=30)), ("+1 h", base + timedelta(hours=1))):
        if cand.date() != now.date():
            continue
        target, err = resolve_autostop(now, cand.time(), cfg)
        if target and target.date() == now.date() and target not in seen:
            out.append((f"{label} ({fmt_hm(target)})", target))
            seen.add(target)
    for t in (time(15, 0), time(15, 15), time(15, 25)):
        target, err = resolve_autostop(now, t, cfg)
        if target and target not in seen:
            out.append((fmt_hm(target), target))
            seen.add(target)
    return out


def parse_iso(s: str | None, tz) -> datetime | None:
    if not s:
        return None
    try:
        d = datetime.fromisoformat(s.strip())
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=tz)


# ------------------------------------------------------------ callback data --
def make_cb(code: str, exp: float, arg: str = "") -> str:
    """Telegram callback_data (max 64 bytes): code|expiry-epoch|arg."""
    data = f"{code}|{int(exp)}|{arg}"
    if len(data.encode()) > 64:
        raise ValueError("callback_data too long")
    return data


def parse_cb(data: str) -> tuple[str, int, str]:
    parts = (data or "").split("|", 2)
    if len(parts) != 3:
        return "", 0, ""
    try:
        return parts[0], int(parts[1]), parts[2]
    except ValueError:
        return "", 0, ""
