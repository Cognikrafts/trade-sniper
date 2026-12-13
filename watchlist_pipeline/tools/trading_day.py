"""Is a date an NSE trading day? Stdlib only: the VM runs it with plain python3 before Docker starts.

    python3 tools/trading_day.py --market-data DIR [--date YYYY-MM-DD]     exit 0 = trading day, 1 = not
    python3 tools/trading_day.py --market-data DIR --date D --previous     prints the trading day before D

Holidays come from DIR/reference/holidays/*.csv, read by pipeline/trading_calendar.py.
"""
import argparse
import importlib.util
import logging
import sys
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent


def calendar_class():
    spec = importlib.util.spec_from_file_location("trading_calendar", HERE.parent / "pipeline" / "trading_calendar.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.TradingCalendar


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--market-data", required=True, help="market_data folder (holidays in reference/holidays/)")
    ap.add_argument("--date", help="YYYY-MM-DD (default: today in Asia/Kolkata)")
    ap.add_argument("--previous", action="store_true", help="print the previous trading day and exit 0")
    a = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(message)s", stream=sys.stderr)
    d = date.fromisoformat(a.date) if a.date else datetime.now(ZoneInfo("Asia/Kolkata")).date()
    cal = calendar_class()(Path(a.market_data) / "reference" / "holidays")
    cal.check_year(d.year)
    if a.previous:
        print(cal.previous_trading_day(d).isoformat())
        return 0
    ok, why = cal.is_trading_day(d)
    print(f"{d}: {why}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
