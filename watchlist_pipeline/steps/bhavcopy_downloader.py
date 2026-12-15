"""
Daily NSE + BSE bhavcopy downloader (equity / cash market).

Setup:
    pip install requests

Usage:
    python bhavcopy_downloader.py                                # today (IST)
    python bhavcopy_downloader.py --date 2026-11-27              # one day
    python bhavcopy_downloader.py --from 2026-01-01 --to 2026-11-27   # backfill range
    python bhavcopy_downloader.py --delivery                     # also NSE delivery-position file
    python bhavcopy_downloader.py --sources nse                  # NSE only
    python bhavcopy_downloader.py --force                        # re-download existing files

Output:
    market_data/bhavcopy/nse/BhavCopy_NSE_CM_YYYYMMDD.csv
    market_data/bhavcopy/bse/BhavCopy_BSE_CM_YYYYMMDD.csv
    market_data/bhavcopy/nse_delivery/sec_bhavdata_full_YYYYMMDD.csv   (with --delivery)
    market_data/logs/bhavcopy.log

Behaviour:
  * Weekends are skipped in ranges (use --include-weekends for special sessions); a single --date is always
    tried, so Budget-day / Muhurat sessions download. HTTP 404 is treated as "holiday or not published yet",
    not as an error (re-run later in the evening for today's file).
  * Existing files are skipped, so the script is safe to run daily or to resume a backfill.
  * Blocks / transient errors (403, 429, 5xx, timeouts) -> rotate User-Agent,
    exponential backoff with jitter, retry.
  * Downloads are validated (real ZIP/CSV, not an HTML error page) before saving.
  * Days before 2024-01-01 have no file in the current (UDiFF) format. For those, the old-format file is
    downloaded instead (NSE cmDDMONYYYYbhav.csv.zip, BSE EQ_ISINCODE_DDMMYY.zip) and converted to the current
    column layout, so every saved file has the same columns. Old files have no company name (NSE) and no
    ticker symbol (BSE): those columns are left blank.
  * BSE answers a missing day with an HTML page instead of 404. When NSE has no file for that day either
    (a holiday), the BSE answer is counted as "not available", not as a failure.
  * Exit code 1 if any download failed (rerun to retry just those), else 0.
"""
import argparse
import csv
import io
import sys
import logging
import random
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

IST = timezone(timedelta(hours=5, minutes=30))
OUT_ROOT = Path("market_data") / "bhavcopy"
LOG_FILE = Path("market_data") / "logs" / "bhavcopy.log"

# {ymd} = YYYYMMDD, {dmy} = DDMMYYYY
SOURCES = {
    "nse": {
        "url": "https://nsearchives.nseindia.com/content/cm/BhavCopy_NSE_CM_0_0_0_{ymd}_F_0000.csv.zip",
        "zipped": True,
        "out": "nse/BhavCopy_NSE_CM_{ymd}.csv",
        "referer": "https://www.nseindia.com/all-reports",
        "legacy": {   # before 2024-01-01
            "url": "https://nsearchives.nseindia.com/content/historical/EQUITIES/{yyyy}/{MON}/cm{ddMONyyyy}bhav.csv.zip",
            "zipped": True,
            "convert": "nse",
        },
    },
    "bse": {
        # Verify against the link on https://www.bseindia.com/markets/marketinfo/BhavCopy.aspx
        "url": "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{ymd}_F_0000.CSV",
        "zipped": False,
        "out": "bse/BhavCopy_BSE_CM_{ymd}.csv",
        "referer": "https://www.bseindia.com/markets/marketinfo/BhavCopy.aspx",
        "legacy": {   # before 2024-01-01
            "url": "https://www.bseindia.com/download/BhavCopy/Equity/EQ_ISINCODE_{dmy6}.zip",
            "zipped": True,
            "convert": "bse",
        },
    },
    "nse_delivery": {   # bhavcopy with delivery quantity / delivery %
        "url": "https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{dmy}.csv",
        "zipped": False,
        "out": "nse_delivery/sec_bhavdata_full_{ymd}.csv",
        "referer": "https://www.nseindia.com/all-reports",
    },
}

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36 Edg/124.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
]

log = logging.getLogger("bhav")


def setup_logging():
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    log.setLevel(logging.INFO)
    for h in (logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()):
        h.setFormatter(fmt)
        log.addHandler(h)


POLITE_S = (3.0, 8.0)  # random wait between two files (a daily run fetches ~3; only the one-time backfill fetches many)


def fetch(session, url, referer, max_attempts=4):
    """Return bytes, or None if the file does not exist (404). Raises after repeated failures."""
    last = "unknown"
    for attempt in range(1, max_attempts + 1):
        headers = {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "*/*",
            "Accept-Language": "en-IN,en;q=0.9",
            "Referer": referer,
        }
        try:
            r = session.get(url, headers=headers, timeout=60)
            if r.status_code == 200:
                return r.content
            if r.status_code == 404:
                return None
            last = f"HTTP {r.status_code}"
        except requests.RequestException as e:
            last = type(e).__name__
        wait = min(60, 2 ** attempt * 2) + random.uniform(0, 2)
        log.warning("  %s (attempt %d/%d) -> new UA, waiting %.0fs", last, attempt, max_attempts, wait)
        time.sleep(wait)
    raise RuntimeError(f"gave up after {max_attempts} attempts: {last}")


def extract_csv(content: bytes, zipped: bool) -> bytes:
    """Validate and return CSV bytes."""
    if zipped:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            names = [n for n in z.namelist() if n.lower().endswith(".csv")]
            if not names:
                raise ValueError("zip has no CSV inside")
            content = z.read(names[0])
    if len(content) < 200 or content.lstrip()[:1] == b"<":
        raise ValueError("response is not a CSV (looks like an HTML/error page)")
    return content


# ------------------------------------------------------------------ old (pre-2024) format -> current layout
LEGACY_BEFORE = datetime(2024, 1, 1).date()      # first day published in the current format (checked Dec 2026)
UDIFF_COLS = ["TradDt", "BizDt", "Sgmt", "Src", "FinInstrmTp", "FinInstrmId", "ISIN", "TckrSymb", "SctySrs",
              "XpryDt", "FininstrmActlXpryDt", "StrkPric", "OptnTp", "FinInstrmNm", "OpnPric", "HghPric", "LwPric",
              "ClsPric", "LastPric", "PrvsClsgPric", "UndrlygPric", "SttlmPric", "OpnIntrst", "ChngInOpnIntrst",
              "TtlTradgVol", "TtlTrfVal", "TtlNbOfTxsExctd", "SsnId", "NewBrdLotQty", "Rmks", "Rsvd1", "Rsvd2",
              "Rsvd3", "Rsvd4"]
LEGACY_MAP = {   # current column <- old column
    "nse": {"FinInstrmId": None, "ISIN": "ISIN", "TckrSymb": "SYMBOL", "SctySrs": "SERIES", "FinInstrmNm": None,
            "OpnPric": "OPEN", "HghPric": "HIGH", "LwPric": "LOW", "ClsPric": "CLOSE", "LastPric": "LAST",
            "PrvsClsgPric": "PREVCLOSE", "TtlTradgVol": "TOTTRDQTY", "TtlTrfVal": "TOTTRDVAL",
            "TtlNbOfTxsExctd": "TOTALTRADES"},
    "bse": {"FinInstrmId": "SC_CODE", "ISIN": "ISIN_CODE", "TckrSymb": None, "SctySrs": "SC_GROUP",
            "FinInstrmNm": "SC_NAME", "OpnPric": "OPEN", "HghPric": "HIGH", "LwPric": "LOW", "ClsPric": "CLOSE",
            "LastPric": "LAST", "PrvsClsgPric": "PREVCLOSE", "TtlTradgVol": "NO_OF_SHRS", "TtlTrfVal": "NET_TURNOV",
            "TtlNbOfTxsExctd": "NO_TRADES"},
}


def convert_legacy(csv_bytes: bytes, exchange: str, day) -> bytes:
    """Rewrite an old-format bhavcopy in the current (UDiFF) column layout."""
    rows = csv.DictReader(io.StringIO(csv_bytes.decode("utf-8-sig", errors="replace")))
    rows.fieldnames = [(c or "").strip().upper() for c in rows.fieldnames]
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(UDIFF_COLS)
    iso, n = day.isoformat(), 0
    for r in rows:
        r = {k: (v or "").strip() for k, v in r.items() if k}
        if not any(r.values()):
            continue
        rec = {"TradDt": iso, "BizDt": iso, "Sgmt": "CM", "Src": exchange.upper(), "FinInstrmTp": "STK",
               "Rmks": "converted_from_legacy_format"}
        for new, old in LEGACY_MAP[exchange].items():
            rec[new] = r.get(old, "") if old else ""
        w.writerow([rec.get(c, "") for c in UDIFF_COLS])
        n += 1
    if n == 0:
        raise ValueError("legacy file has no rows")
    return out.getvalue().encode("utf-8")


def fmt_for(day):
    return {"ymd": day.strftime("%Y%m%d"), "dmy": day.strftime("%d%m%Y"), "dmy6": day.strftime("%d%m%y"),
            "yyyy": day.strftime("%Y"), "MON": day.strftime("%b").upper(),
            "ddMONyyyy": day.strftime("%d%b%Y").upper()}


def download_one(session, src, name, day, nse_missing_today):
    """-> ('saved', bytes, note) | ('missing', None, note). Raises on real failures."""
    fmt = fmt_for(day)
    legacy = src.get("legacy") if day < LEGACY_BEFORE else None
    try:
        content = fetch(session, src["url"].format(**fmt), src["referer"])
        if content is not None:
            return "saved", extract_csv(content, src["zipped"]), ""
        primary_problem = "404"
    except ValueError as e:                         # 200 with an HTML page (BSE does this for missing days)
        if not legacy and not nse_missing_today:
            raise
        primary_problem = str(e)
    if legacy:
        content = fetch(session, legacy["url"].format(**fmt), src["referer"])
        if content is not None:
            try:
                raw = extract_csv(content, legacy["zipped"])
                return "saved", convert_legacy(raw, legacy["convert"], day), " (old format, converted)"
            except (ValueError, zipfile.BadZipFile):
                if not nse_missing_today:
                    raise
    return "missing", None, "" if primary_problem == "404" else " (HTML page; NSE also closed that day)"


def trading_candidates(start, end, weekends=False):
    """Mon-Fri (exchange holidays come back as 404). A single day is always tried, so special weekend sessions
    (Budget day, Muhurat) work with --date; ranges include weekends only with --include-weekends."""
    d = start
    while d <= end:
        if d.weekday() < 5 or weekends or start == end:
            yield d
        d += timedelta(days=1)


def run(start, end, sources, force, weekends=False):
    setup_logging()
    log.info("=== bhavcopy run: %s -> %s | sources=%s ===", start, end, sources)
    session = requests.Session()
    counts = {"saved": 0, "exists": 0, "missing": 0, "failed": 0}
    failures = []

    order = sorted(sources, key=lambda s: s != "nse")          # NSE first: its 404 tells us a day was a holiday
    for day in trading_candidates(start, end, weekends):
        nse_missing_today = False
        for name in order:
            src = SOURCES[name]
            out = OUT_ROOT / src["out"].format(**fmt_for(day))
            tag = f"[{name} {day}]"
            if out.exists() and not force:
                counts["exists"] += 1
                continue
            try:
                status, csv_bytes, note = download_one(session, src, name, day, nse_missing_today)
                if status == "missing":
                    log.info("%s not available (holiday or not published yet)%s", tag, note)
                    counts["missing"] += 1
                    if name == "nse":
                        nse_missing_today = True
                else:
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(csv_bytes)
                    log.info("%s saved %s (%d KB)%s", tag, out, len(csv_bytes) // 1024, note)
                    counts["saved"] += 1
            except (RuntimeError, ValueError, zipfile.BadZipFile) as e:
                log.error("%s FAILED: %s", tag, e)
                counts["failed"] += 1
                failures.append(f"{name}:{day}")
            time.sleep(random.uniform(*POLITE_S))     # be polite, at an irregular pace

    log.info("=== done: %s | failures: %s ===", counts, failures or "none")
    return 1 if failures else 0


def parse_date(s):
    return datetime.strptime(s, "%Y-%m-%d").date()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Download NSE/BSE bhavcopy")
    ap.add_argument("--date", type=parse_date, help="single day, YYYY-MM-DD (default: today IST)")
    ap.add_argument("--from", dest="start", type=parse_date, help="range start, YYYY-MM-DD")
    ap.add_argument("--to", dest="end", type=parse_date, help="range end, YYYY-MM-DD (default: today IST)")
    ap.add_argument("--sources", nargs="+", choices=list(SOURCES), default=["nse", "bse"])
    ap.add_argument("--delivery", action="store_true", help="also download NSE delivery-position file")
    ap.add_argument("--force", action="store_true", help="re-download files that already exist")
    ap.add_argument("--include-weekends", action="store_true",
                    help="also try Saturdays/Sundays in a --from/--to range (special sessions); a single --date always is")
    a = ap.parse_args()

    today = datetime.now(IST).date()
    if a.start:
        start, end = a.start, a.end or today
    else:
        start = end = a.date or today
    srcs = list(a.sources) + (["nse_delivery"] if a.delivery and "nse_delivery" not in a.sources else [])
    sys.exit(run(start, end, srcs, a.force, a.include_weekends))