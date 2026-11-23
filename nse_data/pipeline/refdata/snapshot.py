"""Daily reference snapshot for agent_trader (RULEBOOK-IN v1.0 Step 2b/2d, E5, E6, E10, P26, P27, P29).

    reference_snapshot_<trade date>.json
      meta:     trade_date, eod_date (last trading day before it), generated_at, complete
      datasets: {name: {ok, rows, source, url, error, fetched_at}}
      data:     {name: [rows]}

Fail closed: `complete` is true only when EVERY dataset is ok. agent_trader must make no new
buys or top-ups when the snapshot for today is missing or incomplete (sells are still allowed).

Re-running on the same trade date keeps the datasets that are already ok and retries only the
failed ones, so a timer can call it every few minutes until it is complete.
"""
from __future__ import annotations

import glob
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from ..sources.nse import NSESource
from ..timeutil import TradingCalendar, now_ist
from . import parse
from .sources import NseRefSources

log = logging.getLogger(__name__)

SNAPSHOT_VERSION = 1
ISIN_RE = re.compile(r"IN[A-Z0-9]{10}")

# dataset -> minimum rows for "ok" (a near-empty file is treated as a failure).
MIN_ROWS = {
    "bhavcopy": 500, "high_low_52w": 500, "price_bands": 500, "equity_list": 500,
    "asm": 1, "gsm": 0, "esm": 0, "suspended": 1, "corporate_actions": 1, "board_meetings": 1,
}
DATASETS = tuple(MIN_ROWS)

DDL = """
CREATE TABLE IF NOT EXISTS refdata_status(
  trade_date TEXT, dataset TEXT, ok INTEGER, rows INTEGER, source TEXT, url TEXT,
  error TEXT, fetched_at TEXT, PRIMARY KEY(trade_date, dataset));
"""


@dataclass
class Result:
    ok: bool
    rows: list = field(default_factory=list)
    source: str = ""
    url: str | None = None
    error: str | None = None
    fetched_at: str = ""

    def status(self) -> dict:
        return {"ok": self.ok, "rows": len(self.rows), "source": self.source, "url": self.url,
                "error": self.error, "fetched_at": self.fetched_at}


def trade_dates(cal: TradingCalendar, today: date) -> tuple[date, date]:
    """(trade date, end-of-day date). EOD = last trading day strictly before the trade date."""
    eod = today - timedelta(days=1)
    while not cal.is_trading_day(eod):
        eod -= timedelta(days=1)
    return today, eod


def snapshot_path(out_dir: str, trade_date: date) -> str:
    return os.path.join(out_dir, f"reference_snapshot_{trade_date.isoformat()}.json")


def load_snapshot(out_dir: str, trade_date: date) -> dict | None:
    try:
        with open(snapshot_path(out_dir, trade_date), encoding="utf-8") as fh:
            return json.load(fh)
    except FileNotFoundError:
        return None


class RefDataBuilder:
    def __init__(self, cfg, calendar: TradingCalendar, store=None, alerts=None,
                 sources: NseRefSources | None = None, board_source=None, clock=now_ist):
        self.cfg, self.rc, self.cal = cfg, cfg.refdata, calendar
        self.store, self.alerts, self.clock = store, alerts, clock
        self.src = sources or NseRefSources(cfg.http)
        # board meetings share the cookie-warmed API session (one home-page warm-up per run)
        self.board = board_source or NSESource(cfg.http, session=getattr(self.src, "api", None))
        if store is not None:
            with store.conn:
                store.conn.executescript(DDL)

    # ------------------------------------------------------------ datasets --
    def _manual(self, name: str, trade_date: date):
        for ext in ("csv", "json"):
            p = os.path.join(self.rc.manual_dir, f"{name}_{trade_date.isoformat()}.{ext}")
            if os.path.exists(p):
                with open(p, "rb") as fh:
                    return fh.read(), p
        return None, None

    def _fetch(self, name: str, trade_date: date, eod: date):
        """-> (raw bytes or parsed rows, url, source). Manual override wins over the network."""
        raw, path = self._manual(name, trade_date)
        if raw is not None:
            return raw, path, "manual"
        if name == "bhavcopy":
            raw, url = self.src.bhavcopy(eod)
        elif name == "high_low_52w":
            raw, url = self.src.high_low_52w(eod)
        elif name == "price_bands":
            raw, url = self.src.price_bands(trade_date)
        elif name == "equity_list":
            raw, url = self.src.equity_list(trade_date)
        elif name in ("asm", "gsm", "esm"):
            raw, url = self.src.surveillance(name, trade_date)
        elif name == "suspended":
            raw, url = self.src.suspended(trade_date)
        elif name == "corporate_actions":
            raw, url = self.src.corporate_actions(trade_date, self.rc.ca_lookback_days, self.rc.ca_lookahead_days)
        elif name == "board_meetings":
            f = trade_date - timedelta(days=self.rc.bm_lookback_days)
            t = trade_date + timedelta(days=self.rc.bm_lookahead_days)
            return self.board.board_meetings(f, t), "nse:corporate-board-meetings", "nse"
        else:
            raise ValueError(name)
        return raw, url, "nse"

    def _parse(self, name: str, raw, source: str):
        series = tuple(self.rc.eod_series)
        if name == "bhavcopy":
            return parse.parse_bhavcopy(raw, series)
        if name == "high_low_52w":
            return parse.parse_52w(raw, series)
        if name == "price_bands":
            return parse.parse_price_bands(raw)
        if name == "equity_list":
            return parse.parse_equity_list(raw)
        if name in ("asm", "gsm", "esm"):
            return parse.parse_surveillance(raw, name)
        if name == "suspended":
            return parse.parse_suspended(raw)
        if name == "corporate_actions":
            return parse.parse_corporate_actions(raw)
        if name == "board_meetings":
            return parse.parse_manual_board_meetings(raw) if source == "manual" else parse.board_meeting_rows(raw)
        raise ValueError(name)

    def _check(self, name: str, rows: list, eod: date) -> str | None:
        if len(rows) < MIN_ROWS[name]:
            return f"only {len(rows)} rows (expected >= {MIN_ROWS[name]})"
        if name == "bhavcopy":
            dates = {r["date"] for r in rows if r.get("date")}
            if dates and dates != {eod.isoformat()}:
                return f"stale or wrong file: trade dates {sorted(dates)[:3]} != {eod.isoformat()}"
            if sum(1 for r in rows if r.get("close")) < MIN_ROWS[name]:
                return "too few rows with a close price"
        if name == "high_low_52w" and sum(1 for r in rows if r.get("high_52w")) < MIN_ROWS[name]:
            return "too few rows with an adjusted 52-week high"
        if name == "equity_list" and sum(1 for r in rows if ISIN_RE.fullmatch(r["isin"] or "")) < MIN_ROWS[name]:
            return "too few valid ISINs"
        return None

    def fetch_one(self, name: str, trade_date: date, eod: date) -> Result:
        at = self.clock().isoformat(timespec="seconds")
        try:
            raw, url, source = self._fetch(name, trade_date, eod)
            rows = self._parse(name, raw, source)
            err = self._check(name, rows, eod)
            if err:
                return Result(False, rows, source, url, err, at)
            return Result(True, rows, source, url, None, at)
        except Exception as e:  # noqa: BLE001 - one dataset failing must not stop the others
            log.warning("refdata %s failed: %s", name, e)
            return Result(False, [], "nse", None, f"{type(e).__name__}: {e}"[:500], at)

    # ------------------------------------------------------------ snapshot --
    def build(self, trade_date: date | None = None, force: bool = False, dry_run: bool = False,
              only: list[str] | None = None) -> dict:
        now = self.clock()
        trade_date = trade_date or now.date()
        trade_date, eod = trade_dates(self.cal, trade_date)
        prev = None if (force or dry_run) else load_snapshot(self.rc.out_dir, trade_date)
        if prev and prev.get("meta", {}).get("complete"):
            return {"trade_date": trade_date.isoformat(), "skipped": "already complete", "complete": True}

        datasets, data = {}, {}
        for name in DATASETS:
            if only and name not in only:
                if prev and name in prev.get("datasets", {}):
                    datasets[name], data[name] = prev["datasets"][name], prev["data"].get(name, [])
                continue
            if prev and prev.get("datasets", {}).get(name, {}).get("ok"):
                datasets[name], data[name] = prev["datasets"][name], prev["data"].get(name, [])
                continue
            r = self.fetch_one(name, trade_date, eod)
            datasets[name], data[name] = r.status(), r.rows

        failed = sorted(n for n in DATASETS if not datasets.get(n, {}).get("ok"))
        year_missing = not any(h.year == trade_date.year for h in self.cal.holidays)
        snap = {
            "meta": {"version": SNAPSHOT_VERSION, "trade_date": trade_date.isoformat(),
                     "eod_date": eod.isoformat(), "generated_at": now.isoformat(timespec="seconds"),
                     "complete": not failed, "failed": failed,
                     "trading_day": self.cal.is_trading_day(trade_date),
                     "holidays_missing_for_year": year_missing,
                     "note": "complete=false -> no new buys/top-ups today (RULEBOOK-IN v1.0 Step 2d)"},
            "datasets": datasets,
            "data": data,
        }
        summary = {"trade_date": trade_date.isoformat(), "eod_date": eod.isoformat(), "complete": not failed,
                   "failed": failed, "rows": {n: datasets[n]["rows"] for n in datasets}}
        if dry_run:
            summary["errors"] = {n: datasets[n]["error"] for n in failed}
            return summary

        self._write(snap, trade_date)
        self._record(trade_date, datasets)
        self._alert(trade_date, failed, datasets, year_missing, now)
        self._cleanup(trade_date)
        summary["path"] = snapshot_path(self.rc.out_dir, trade_date)
        return summary

    def _write(self, snap: dict, trade_date: date):
        os.makedirs(self.rc.out_dir, exist_ok=True)
        path = snapshot_path(self.rc.out_dir, trade_date)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(snap, fh, separators=(",", ":"), default=str)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)                      # atomic: readers never see a half-written file

    def _record(self, trade_date: date, datasets: dict):
        if self.store is None:
            return
        with self.store.conn:
            for n, s in datasets.items():
                self.store.conn.execute(
                    "INSERT OR REPLACE INTO refdata_status VALUES(?,?,?,?,?,?,?,?)",
                    (trade_date.isoformat(), n, int(bool(s["ok"])), s["rows"], s["source"], s["url"],
                     s["error"], s["fetched_at"]))

    def _alert(self, trade_date, failed, datasets, year_missing, now: datetime):
        if self.alerts is None:
            return
        if year_missing:
            self.alerts.emit("WARN", "HOLIDAYS_MISSING", f"No NSE holidays for {trade_date.year} in holidays.csv "
                             "(terraform nse_holidays): agent_trader will not run (Step 0a)", now=now)
        if failed:
            detail = "; ".join(f"{n}: {datasets[n]['error']}" for n in failed)
            self.alerts.emit("ERROR", "REFDATA_INCOMPLETE",
                             f"{trade_date}: {len(failed)} of {len(DATASETS)} datasets failed -> no new buys today. "
                             f"{detail}", now=now, key_extra=",".join(failed))
        else:
            self.alerts.emit("INFO", "REFDATA_COMPLETE", f"{trade_date}: all {len(DATASETS)} datasets ok", now=now)

    def _cleanup(self, trade_date: date):
        cutoff = trade_date - timedelta(days=self.rc.keep_days)
        for p in glob.glob(os.path.join(self.rc.out_dir, "reference_snapshot_*.json")):
            try:
                d = date.fromisoformat(os.path.basename(p)[len("reference_snapshot_"):-len(".json")])
            except ValueError:
                continue
            if d < cutoff:
                os.remove(p)


def status(cfg, trade_date: date) -> dict:
    snap = load_snapshot(cfg.refdata.out_dir, trade_date)
    if snap is None:
        return {"trade_date": trade_date.isoformat(), "exists": False, "complete": False}
    return {"trade_date": trade_date.isoformat(), "exists": True, **{k: snap["meta"][k] for k in
            ("complete", "failed", "eod_date", "generated_at")},
            "datasets": {n: {k: s[k] for k in ("ok", "rows", "source", "error")} for n, s in snap["datasets"].items()}}
