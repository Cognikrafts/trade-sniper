"""Loads config.toml and holds small helpers shared by the scripts."""
import csv
import os
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent


def minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def load(path=HERE / "config.toml"):
    path = Path(path)
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    cfg = SimpleNamespace(**{k: SimpleNamespace(**v) for k, v in raw.items()})
    cfg.data.data_dir = Path(os.environ.get("NSE_DATA_DIR")
                             or path.resolve().parent / cfg.data.data_dir)
    cfg.daily.login_deadline = minutes(cfg.daily.login_deadline)
    cfg.daily.login_reminders = [minutes(t) for t in cfg.daily.login_reminders]
    cfg.recorder.stop_time = minutes(cfg.recorder.stop_time)
    for name in ("entry_start", "entry_end", "flat_time"):
        setattr(cfg.session, name, minutes(getattr(cfg.session, name)))
    if cfg.strategy.zone_location not in ("discount", "outside"):
        raise SystemExit('zone_location must be "discount" or "outside"')
    if cfg.strategy.leg_start not in ("previous", "today"):
        raise SystemExit('leg_start must be "previous" or "today"')
    return cfg


def replace(tmp, path):
    """os.replace, retried because Windows virus scanners briefly lock new files."""
    for attempt in range(20):
        try:
            return os.replace(tmp, path)
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def shift_month(month, n):
    """shift_month("2026-01", -1) -> "2025-12" """
    y, m = map(int, month.split("-"))
    total = y * 12 + m - 1 + n
    return f"{total // 12:04d}-{total % 12 + 1:02d}"


def read_shortlist(cfg):
    path = cfg.data.data_dir / "shortlist.csv"
    if not path.exists():
        raise SystemExit("No shortlist yet. Run: python shortlist.py")
    return read_picks(path)


def read_picks(path):
    """{month: [symbols, most liquid first]}"""
    out = {}
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            out.setdefault(r["month"], []).append(r["symbol"])
    return out


def candle_file(cfg, symbol, month):
    return cfg.data.data_dir / "minute" / symbol / f"{month}.csv"
