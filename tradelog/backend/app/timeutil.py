"""All timestamps are stored as naive datetimes in IST (Asia/Kolkata),
which is how Kite returns them. Single-user, single-market app, so this
keeps queries and display simple."""
from datetime import datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def parse_dt(v) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.astimezone(IST).replace(tzinfo=None) if v.tzinfo else v
    s = str(v).strip().replace("Z", "")
    for fmt in (None, "%d-%m-%Y %H:%M:%S", "%d/%m/%Y %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.fromisoformat(s) if fmt is None else datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


BUCKETS = [
    (time(9, 15), time(9, 45), "09:15-09:45 Open"),
    (time(9, 45), time(11, 30), "09:45-11:30 Morning"),
    (time(11, 30), time(13, 30), "11:30-13:30 Midday"),
    (time(13, 30), time(15, 0), "13:30-15:00 Afternoon"),
    (time(15, 0), time(15, 31), "15:00-15:30 Close"),
]


def time_bucket(dt: datetime | None) -> str:
    if not dt:
        return "Unknown"
    t = dt.time()
    for start, end, label in BUCKETS:
        if start <= t < end:
            return label
    return "Outside hours"
