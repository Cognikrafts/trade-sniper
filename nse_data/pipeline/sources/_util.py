from __future__ import annotations
from datetime import date, datetime, timedelta
from ..timeutil import IST, to_ist

_FORMATS = ["%d-%b-%Y %H:%M:%S", "%d-%b-%Y %H:%M", "%d-%b-%Y", "%d-%m-%Y %H:%M:%S", "%d-%m-%Y %H:%M",
            "%d-%m-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y",
            "%d %b %Y %H:%M:%S", "%d %b %Y"]


def parse_dt(value) -> datetime | None:
    if value in (None, "", "-", "null"):
        return None
    if isinstance(value, datetime):
        return to_ist(value)
    s = str(value).strip()
    try:
        return to_ist(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        pass
    for fmt in _FORMATS:
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def parse_d(value) -> date | None:
    dt = parse_dt(value)
    return dt.date() if dt else None


def norm_basis(value) -> str | None:
    s = str(value or "").lower()
    if "consol" in s:
        return "consolidated"
    if "standalone" in s or s.strip() in ("s", "stand alone"):
        return "standalone"
    return None


def clean_url(u, base: str = "") -> str | None:
    if not u or str(u).strip() in ("-", "null", "None"):
        return None
    u = str(u).strip()
    if u.endswith("/null") or u.endswith("/-"):
        return None
    if u.startswith("/"):
        return base.rstrip("/") + u
    return u


def day_chunks(from_d: date, to_d: date, days: int = 1):
    d = from_d
    while d <= to_d:
        e = min(to_d, d + timedelta(days=days - 1))
        yield d, e
        d = e + timedelta(days=1)
