"""Step 1: pick liquid stocks for each month, using only earlier bhavcopy data.

    python shortlist.py                            past months, for the backtest
    python shortlist.py --live                     this month, for paper trading
    python shortlist.py --live --month 2027-01     a chosen month
"""
import argparse
import calendar
import csv
import gzip
import io
import os
import re
import traceback
import zipfile
from array import array
from collections import defaultdict
from datetime import date, datetime
from pathlib import Path
from statistics import median

import cloud
import settings

# The three NSE equity bhavcopy layouts:
# (symbol, series, date, high, low, close, turnover, turnover multiplier)
LAYOUTS = [
    ("SYMBOL", "SERIES", "TIMESTAMP", "HIGH", "LOW", "CLOSE", "TOTTRDVAL", 1),
    ("TCKRSYMB", "SCTYSRS", "TRADDT", "HGHPRIC", "LWPRIC", "CLSPRIC", "TTLTRFVAL", 1),
    ("SYMBOL", "SERIES", "DATE1", "HIGH_PRICE", "LOW_PRICE", "CLOSE_PRICE", "TURNOVER_LACS", 1e5),
]
DATE_FORMATS = ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%y")


def parse_date(text):
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise ValueError(f"unknown date format: {text!r}")


MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def file_month(name):
    """"YYYY-MM" from the date in a file name, or None if it has no clear date."""
    name = name.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for pattern, order in ((r"(?<!\d)(20\d\d)[-_]?(\d\d)[-_]?(\d\d)(?!\d)", (0, 1)),
                           (r"(?<!\d)(\d\d)[-_]?(\d\d)[-_]?(20\d\d)(?!\d)", (2, 1)),
                           (rf"(?<!\d)(\d\d)[-_]?({'|'.join(MONTHS)})[-_]?(20\d\d)(?!\d)", (2, 1))):
        for found in re.findall(pattern, name):
            year, month = (found[i] for i in order)
            month = MONTHS.index(month) + 1 if month in MONTHS else int(month)
            if 1 <= month <= 12:
                return f"{year}-{month:02d}"
    return None


def in_range(name, first_month, last_month):
    """False only when the file name clearly shows another period."""
    month = file_month(name)
    return month is None or first_month <= month <= last_month


def open_texts(folder, first_month, last_month):
    """Yield (name, text stream) for every CSV, including those inside zips."""
    for path in sorted(Path(folder).rglob("*")):
        if not in_range(path.name, first_month, last_month):
            continue
        if path.name.lower().endswith(".csv.gz"):
            with gzip.open(path, "rt", newline="", encoding="utf-8-sig", errors="replace") as f:
                yield str(path), f
        elif path.suffix.lower() == ".csv":
            with open(path, newline="", encoding="utf-8-sig", errors="replace") as f:
                yield str(path), f
        elif path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for name in z.namelist():
                    if name.lower().endswith(".csv"):
                        with z.open(name) as raw:
                            yield f"{path}/{name}", io.TextIOWrapper(
                                raw, encoding="utf-8-sig", errors="replace", newline="")


def by_day(packed):
    """{day number: (turnover, range %, close)}"""
    return {packed[i]: tuple(packed[i + 1:i + 4]) for i in range(0, len(packed), 4)}


def join_renamed(data, seen):
    """Move days saved under an old symbol to the company's newest one, matched by ISIN.

    seen = {symbol: (last day, ISIN)}. Kite only knows the newest symbol.
    """
    newest = {}
    for symbol, (day, isin) in seen.items():
        if isin and day > newest.get(isin, (0, ""))[0]:
            newest[isin] = (day, symbol)
    for old, (day, isin) in seen.items():
        new = newest[isin][1] if isin else old
        if new != old:
            for symbols in data.values():
                if old in symbols:
                    symbols[new].extend(symbols.pop(old))


def read_bhavcopy(folder, first_month, last_month):
    """Return ({month: {symbol: packed days}}, unreadable files with their columns).

    Days are packed into arrays so that years of data fit in a 1 GB VM.
    """
    seen = {}
    out = defaultdict(lambda: defaultdict(lambda: array("d")))
    bad, dates = [], {}
    for name, stream in open_texts(folder, first_month, last_month):
        rows = csv.reader(stream)
        head = {h.strip().upper(): i for i, h in enumerate(next(rows, []))}
        layout = next((x for x in LAYOUTS if all(c in head for c in x[:7])), None)
        if layout is None:
            bad.append(f"{name} (columns: {', '.join(head)[:300]})")
            continue
        sym, ser, day, hi, lo, close, value = (head[c] for c in layout[:7])
        isin = head.get("ISIN")
        for r in rows:
            if len(r) <= max(sym, ser, day, hi, lo, close, value) or r[ser].strip() != "EQ":
                continue
            text = r[day].strip()
            if text not in dates:
                dates[text] = parse_date(text)
            d = dates[text]
            month = f"{d:%Y-%m}"
            if not first_month <= month <= last_month:
                continue
            try:
                h, l, c, v = float(r[hi]), float(r[lo]), float(r[close]), float(r[value])
            except ValueError:
                continue
            if c > 0:
                name = r[sym].strip()
                out[month][name].extend((d.toordinal(), v * layout[7], 100 * (h - l) / c, c))
                if isin is not None and d.toordinal() >= seen.get(name, (0, ""))[0]:
                    seen[name] = (d.toordinal(), r[isin].strip())
    join_renamed(out, seen)
    return out, bad


def pick(data, month, s):
    """Most-traded qualifying symbols for `month`, or None if the history is too thin."""
    before = [settings.shift_month(month, -i) for i in range(1, s.lookback_months + 1)]
    days = 0
    rows = defaultdict(dict)
    for m in before:
        seen = {d for packed in data.get(m, {}).values() for d in packed[::4]}
        if len(seen) < s.min_days_per_month:
            return None
        days += len(seen)
        for symbol, packed in data[m].items():
            rows[symbol].update(by_day(packed))
    ranked = []
    for symbol, history in rows.items():
        if len(history) < 0.9 * days:
            continue
        price = history[max(history)][2]
        if (s.min_price <= price <= s.max_price
                and median(v[1] for v in history.values()) >= s.min_range_pct):
            ranked.append((-median(v[0] for v in history.values()), symbol))
    return [symbol for _, symbol in sorted(ranked)[:s.size]]


def last_completed_month(today=None):
    return settings.shift_month(f"{today or date.today():%Y-%m}", -1)


def bhavcopy_folder(cfg, first_month, last_month):
    """The local folder, or on the VM a copy of the needed files from the bhavcopy bucket."""
    bucket = os.environ.get("BHAVCOPY_BUCKET")
    if bucket and cloud.enabled():
        folder = cfg.data.data_dir / "bhavcopy"
        folder.mkdir(parents=True, exist_ok=True)
        n = cloud.sync(os.environ.get("BHAVCOPY_PREFIX", ""), folder,
                       lambda name: in_range(name, first_month, last_month), bucket)
        print(f"{n} new bhavcopy files copied from the bucket", flush=True)
        return folder
    folder = cfg.data.bhavcopy_dir
    if not folder or not Path(folder).is_dir():
        raise SystemExit("Set bhavcopy_dir in config.toml to your bhavcopy folder first.")
    return folder


def write_picks(path, picks):
    """Replaces the file in one step, because the recorder may be reading it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["month", "rank", "symbol"])
        for m, symbols in sorted(picks.items()):
            w.writerows((m, i, x) for i, x in enumerate(symbols, 1))
    settings.replace(tmp, path)


def build_live(cfg, month=None):
    """Pick one month's stocks for paper trading, keeping months picked earlier."""
    month = month or f"{date.today():%Y-%m}"
    back = settings.shift_month(month, -cfg.shortlist.lookback_months)
    last = settings.shift_month(month, -1)
    data, bad = read_bhavcopy(bhavcopy_folder(cfg, back, last), back, last)
    newest = max((d for p in data.get(last, {}).values() for d in p[::4]), default=0)
    y, m = map(int, last.split("-"))
    month_end = date(y, m, calendar.monthrange(y, m)[1]).toordinal()
    chosen = pick(data, month, cfg.shortlist) if newest >= month_end - 5 else None
    if not chosen:
        raise SystemExit(f"Cannot pick stocks for {month}: complete bhavcopy data is needed "
                         f"from {back} to {last}."
                         + (f" Newest day found: {date.fromordinal(int(newest))}." if newest else "")
                         + (f" Unreadable file: {bad[0]}" if bad else ""))
    path = cfg.data.data_dir / "live_shortlist.csv"
    picks = settings.read_picks(path) if path.exists() else {}
    write_picks(path, {**picks, month: chosen})
    print(f"{month}: {', '.join(chosen)}\n-> {path}")
    return chosen


def for_month(cfg, month, tg):
    """This month's stocks, picked now from the bhavcopy files if that isn't done yet."""
    path = cfg.data.data_dir / "live_shortlist.csv"
    cloud.download("live_shortlist.csv", path)
    picks = settings.read_picks(path).get(month) if path.exists() else None
    if picks:
        return picks
    try:
        picks = build_live(cfg, month)
        tg.send(f"New shortlist for {month}: {', '.join(picks)}")
        cloud.upload(path, "live_shortlist.csv")
    except (Exception, SystemExit) as e:
        traceback.print_exc()
        tg.send(f"MONTHLY SHORTLIST PROBLEM: {str(e)[:1000]}")
    return picks


def build(cfg, today=None):
    last = last_completed_month(today)
    end = min(cfg.data.end_month or last, last)
    months = [settings.shift_month(end, -i) for i in range(cfg.data.years * 12 - 1, -1, -1)]
    first = settings.shift_month(months[0], -cfg.shortlist.lookback_months)
    data, bad = read_bhavcopy(bhavcopy_folder(cfg, first, end), first, end)
    if bad:
        print(f"Skipped {len(bad)} files with an unrecognised layout, e.g. {bad[0]}")
    picks, skipped = {}, []
    for m in months:
        chosen = pick(data, m, cfg.shortlist)
        if chosen:
            picks[m] = chosen
        else:
            skipped.append(m)
    if skipped:
        print(f"WARNING: no shortlist for {len(skipped)} months (missing bhavcopy data or no "
              f"qualifying stock): {', '.join(skipped)}")
    if not picks:
        raise SystemExit("No month could be shortlisted. Check the bhavcopy files and dates."
                         + (f" Unreadable file: {bad[0]}" if bad else ""))
    path = cfg.data.data_dir / "shortlist.csv"
    write_picks(path, picks)
    print(f"{len(picks)} months, {len({x for v in picks.values() for x in v})} different stocks "
          f"-> {path}")
    return picks


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", help="pick stocks for paper trading")
    ap.add_argument("--month", help="YYYY-MM, with --live")
    args = ap.parse_args()
    if args.live:
        build_live(settings.load(), args.month)
    else:
        build(settings.load())
