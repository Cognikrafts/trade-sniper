"""Trading ledger: CSV files are the record, and ledger.xlsx is rebuilt from them.

Put your own notes in notes.csv (date, symbol, in, note). It is never overwritten.
"""
import csv

import cloud
import settings
from engine import TRADE_FIELDS

TRADES = ["mode"] + TRADE_FIELDS
SHORTLIST = ["mode", "date", "rank", "symbol", "direction", "result"]
DAILY = ["mode", "date", "status", "watched", "with_direction", "signals", "trades", "wins",
         "losses", "charges", "net", "balance"]
NOTES = ["date", "symbol", "in", "note"]
FILES = {"trades.csv": TRADES, "shortlist.csv": SHORTLIST, "daily.csv": DAILY}


def folder(cfg):
    path = cfg.data.data_dir / "ledger"
    path.mkdir(parents=True, exist_ok=True)
    return path


def read(path):
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def write(path, fields, rows):
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields)
        w.writeheader()
        w.writerows(rows)
    settings.replace(tmp, path)


def put_day(cfg, name, mode, day, rows):
    """Replace one day's rows, so writing the same day twice never duplicates anything."""
    path = folder(cfg) / name
    kept = [r for r in read(path) if (r["mode"], r["date"]) != (mode, day)]
    rows = [{"mode": mode, "date": day, **r} for r in rows]
    write(path, FILES[name], sorted(kept + rows, key=lambda r: r["date"]))


def balance(cfg, mode):
    return cfg.risk.capital + sum(
        float(t["pnl"]) for t in read(folder(cfg) / "trades.csv") if t["mode"] == mode)


def restore(cfg):
    """On a new VM, fetch the existing ledger from the bucket before adding to it."""
    for name in FILES:
        path = folder(cfg) / name
        if not path.exists():
            cloud.download(f"ledger/{name}", path)


def day_files(cfg, mode, day):
    """The CSVs to share: every trade so far, plus this day's shortlist and summary."""
    out = [folder(cfg) / "trades.csv"]
    if not out[0].exists():
        write(out[0], TRADES, [])
    for name in ("shortlist.csv", "daily.csv"):
        rows = [r for r in read(folder(cfg) / name) if (r["mode"], r["date"]) == (mode, day)]
        path = folder(cfg) / f"{name[:-4]}_{day}.csv"
        write(path, FILES[name], rows)
        out.append(path)
    return out


def number(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return text


def summary(trades, capital):
    """[(mode, trades, win rate, net, average R, max drawdown, balance)]"""
    out = []
    for mode in ("paper", "live"):
        mine = [t for t in trades if t["mode"] == mode]
        if not mine:
            continue
        pnl = [float(t["pnl"]) for t in mine]
        equity = peak = drawdown = 0
        for p in pnl:
            equity += p
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
        out.append((mode, len(mine), sum(p > 0 for p in pnl) / len(pnl), equity,
                    sum(float(t["r"]) for t in mine) / len(mine), drawdown, capital + equity))
    return out


def workbook(cfg):
    """Rebuild ledger.xlsx. Returns its path, or None if openpyxl is not installed."""
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        from openpyxl.utils import get_column_letter
    except ImportError:
        return None
    base = folder(cfg)
    cloud.download("notes.csv", base / "notes.csv")
    if not (base / "notes.csv").exists():
        write(base / "notes.csv", NOTES, [])
        cloud.upload(base / "notes.csv", "notes.csv")
    notes = {(r["date"], r["symbol"], r["in"]): r["note"] for r in read(base / "notes.csv")}
    trades = read(base / "trades.csv")
    book = Workbook()
    book.remove(book.active)

    def sheet(title, head, rows):
        ws = book.create_sheet(title)
        ws.append(head)
        for row in rows:
            ws.append(list(row))
        for cell in ws[1]:
            cell.font = Font(bold=True)
        for i, name in enumerate(head, 1):
            ws.column_dimensions[get_column_letter(i)].width = max(12, len(name) + 2)
        ws.freeze_panes = "A2"
        return ws

    ws = sheet("Summary", ["Mode", "Trades", "Win rate", "Net Rs", "Average R", "Max drawdown Rs",
                           "Balance Rs"], summary(trades, cfg.risk.capital))
    for row in ws.iter_rows(min_row=2):
        row[2].number_format = "0%"
        for cell in row[3:]:
            cell.number_format = "#,##0.00"
    for title, name in (("Daily", "daily.csv"), ("Shortlist", "shortlist.csv")):
        sheet(title, FILES[name], ([number(r[k]) for k in FILES[name]] for r in read(base / name)))
    sheet("Trades", TRADES + ["note"],
          ([number(t[k]) for k in TRADES] + [notes.get((t["date"], t["symbol"], t["in"]), "")]
           for t in trades))
    path = base / "ledger.xlsx"
    tmp = base / "ledger.tmp.xlsx"
    book.save(tmp)
    try:
        settings.replace(tmp, path)
    except PermissionError:                                   # open in Excel on this PC
        print(f"ledger.xlsx is open, so the new version was saved as {tmp.name}", flush=True)
        return tmp
    return path


def backup(cfg, extra=()):
    for path in [folder(cfg) / name for name in FILES] + list(extra):
        if path.exists():
            cloud.upload(path, f"ledger/{path.name}")
