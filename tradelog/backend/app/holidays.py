"""NSE holidays from the pipeline's yearly files (<watchlist>/reference/holidays/*.csv), and whether the market is open now.

NSE changes the date format between years (26-Jan-2026, 26-Jan-27), so every usual one is read. A year without a file is
reported as missing: its weekdays all count as trading days."""
import csv
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

from .config import settings

OPEN, CLOSE = time(9, 15), time(15, 30)
FORMATS = ("%d-%b-%Y", "%d-%b-%y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%B-%Y", "%d %b %Y", "%d %B %Y")
SPECIAL = ("trading", "special", "session")          # the file's `type` column: the market opens on that day


def _date(text: str) -> date | None:
    for f in FORMATS:
        try:
            return datetime.strptime(text.strip(), f).date()
        except ValueError:
            pass
    return None


@lru_cache(maxsize=32)
def _read(path: str, changed: int) -> tuple:
    """((date, name, is a special session), ...) of one file."""
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = [{(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if isinstance(v, str)} for r in csv.DictReader(f)]
    out = []
    for r in rows:
        d = _date(r.get("date") or r.get("holiday_date") or r.get("holiday date") or "")
        if d:
            out.append((d, r.get("description") or r.get("holiday") or "Holiday", r.get("type", "").lower() in SPECIAL))
    return tuple(out)


def load() -> dict[date, tuple[str, bool]]:
    out = {}
    for f in sorted(Path(settings.watchlist_dir or ".", "reference", "holidays").glob("*.csv")):
        try:
            out.update({d: (name, special) for d, name, special in _read(str(f), f.stat().st_mtime_ns)})
        except (OSError, ValueError, csv.Error):
            continue
    return out


def trading_day(d: date, days: dict | None = None) -> bool:
    """A normal session. Special weekend sessions do not count: nothing runs on them."""
    found = (load() if days is None else days).get(d)
    return d.weekday() < 5 and (found is None or found[1])


def _item(d: date, name: str, special: bool, today: date) -> dict:
    return {"date": d.isoformat(), "weekday": f"{d:%A}", "name": name.rstrip("* "), "special": special, "evening": name.endswith("*"),
            "weekend": d.weekday() >= 5, "past": d < today, "in_days": (d - today).days}


def status(now: datetime, days: dict | None = None) -> dict:
    """open / before / closed, why, and the next session and holiday."""
    days, today = load() if days is None else days, now.date()
    normal = trading_day(today, days)
    state = "open" if normal and OPEN <= now.time() < CLOSE else "before" if normal and now.time() < OPEN else "closed"
    reason = None if normal else days[today][0].rstrip("* ") if today in days and today.weekday() < 5 else "weekend"
    nxt = today
    while not (trading_day(nxt, days) and (nxt > today or state == "before")):
        nxt += timedelta(days=1)
    ahead = [d for d in sorted(days) if d > today and d.weekday() < 5 and not days[d][1]]
    return {"state": state, "reason": reason, "next_session": nxt.isoformat(), "time": now.isoformat(timespec="minutes"),
            "today": today.isoformat(), "next_holiday": _item(ahead[0], *days[ahead[0]], today) if ahead else None}


def overview(now: datetime, year: int | None = None) -> dict:
    """One year's list. Without a year: this one, or the next one once this year has no holiday left."""
    days = load()
    now_state = status(now, days)
    ahead = now_state["next_holiday"]
    year = year or (int(ahead["date"][:4]) if ahead else now.year)
    years = sorted({d.year for d in days})
    return {"year": year, "years": years, "missing": year not in years, "status": now_state,
            "items": [_item(d, *days[d], now.date()) for d in sorted(days) if d.year == year]}
