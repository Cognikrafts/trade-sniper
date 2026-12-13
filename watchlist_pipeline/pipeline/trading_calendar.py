"""NSE trading calendar from yearly holiday files in market_data/reference/holidays/.

One CSV per year, named with the year (NSE_holidays_2027.csv). Save NSE's Excel/PDF list as CSV first.
It needs one date column; its name may be date / Date / holiday_date / trading_date / "Date (DD-MMM-YYYY)".
Optional column `type`: rows with type == "trading" are special sessions on a weekend (Muhurat / Budget day);
every other row is a holiday.
"""
from __future__ import annotations

import csv
import logging
import re
from datetime import date, datetime, timedelta
from pathlib import Path

log = logging.getLogger("pipeline.calendar")

DATE_FORMATS = ["%Y-%m-%d", "%d-%b-%Y", "%d-%B-%Y", "%d/%m/%Y", "%d-%m-%Y", "%d %b %Y", "%d %B %Y", "%b %d, %Y",
                "%B %d, %Y", "%Y/%m/%d", "%d.%m.%Y", "%d-%b-%y"]


def parse_date(text: str) -> date | None:
    t = re.sub(r"\s+", " ", str(text).strip())
    if not t:
        return None
    for f in DATE_FORMATS:
        try:
            return datetime.strptime(t, f).date()
        except ValueError:
            continue
    return None


class TradingCalendar:
    def __init__(self, holidays_dir: Path, on_missing_year: str = "warn"):
        self.dir = holidays_dir
        self.on_missing_year = on_missing_year
        self.holidays: dict[date, str] = {}
        self.special_sessions: set[date] = set()
        self.years: set[int] = set()
        self.files: list[Path] = []
        self._load()

    def _load(self) -> None:
        if not self.dir.exists():
            return
        for p in sorted(self.dir.glob("*.csv")):
            m = re.search(r"(19|20)\d{2}", p.stem)
            n = self._load_file(p)
            if n:
                self.files.append(p)
                if m:
                    self.years.add(int(m.group(0)))
            log.info("holidays: %s -> %d rows", p.name, n)

    def _load_file(self, p: Path) -> int:
        with open(p, encoding="utf-8-sig", newline="") as fh:
            rows = list(csv.DictReader(fh))
        if not rows:
            return 0
        cols = list(rows[0].keys())
        norm = {c: re.sub(r"[^a-z]", "", (c or "").lower()) for c in cols}
        date_col = next((c for c in cols if norm[c] in ("date", "holidaydate", "tradingdate")), None) \
            or next((c for c in cols if "date" in norm[c]), None)
        type_col = next((c for c in cols if norm[c] == "type"), None)
        desc_col = next((c for c in cols if norm[c] in ("description", "holiday", "occasion", "name")), None)
        if not date_col:
            log.error("holidays: %s has no date column (columns: %s) -> ignored", p.name, cols)
            return 0
        n = 0
        for r in rows:
            d = parse_date(r.get(date_col, ""))
            if not d:
                if any((v or "").strip() for v in r.values()):
                    log.warning("holidays: %s: cannot read date %r -> row skipped", p.name, r.get(date_col))
                continue
            self.years.add(d.year)
            if type_col and (r.get(type_col) or "").strip().lower() in ("trading", "special", "session"):
                self.special_sessions.add(d)
            else:
                self.holidays[d] = (r.get(desc_col) or "").strip() if desc_col else ""
            n += 1
        return n

    def check_year(self, year: int) -> None:
        if year in self.years:
            return
        msg = (f"No holiday file for {year} in {self.dir} - copy NSE's {year} holiday list there "
               f"(e.g. NSE_holidays_{year}.csv).")
        if self.on_missing_year == "fail":
            raise RuntimeError(msg)
        log.warning("%s Treating every weekday as a trading day.", msg)

    def is_trading_day(self, d: date) -> tuple[bool, str]:
        if d in self.special_sessions:
            return True, "special trading session"
        if d.weekday() >= 5:
            return False, "weekend"
        if d in self.holidays:
            return False, f"exchange holiday: {self.holidays[d] or 'holiday'}"
        return True, "trading day"

    def previous_trading_day(self, d: date) -> date:
        d -= timedelta(days=1)
        while not self.is_trading_day(d)[0]:
            d -= timedelta(days=1)
        return d
