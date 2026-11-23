"""A4 Reference data - reads nse_data's reference_snapshot_<trade date>.json (read-only).

Rulebook Step 2d: if the snapshot for today is missing or incomplete -> `buys_allowed` False
(no new buys / top-ups), sells unaffected. This module never fetches from NSE itself.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import date

SUPPORTED_SNAPSHOT_VERSION = 1


@dataclass
class Reference:
    trade_date: date
    ok: bool                                   # complete snapshot of today's date
    reason: str = ""
    eod_date: str | None = None
    failed: list[str] = field(default_factory=list)
    master: dict = field(default_factory=dict)          # isin -> {symbol, series, name}
    by_symbol: dict = field(default_factory=dict)       # symbol -> isin
    eod: dict = field(default_factory=dict)             # symbol -> bhavcopy row (EQ/BE/BZ)
    high_52w: dict = field(default_factory=dict)        # symbol -> adjusted 52w high (NSE)
    bands: dict = field(default_factory=dict)           # (symbol, series) -> band_pct | None
    surveillance: dict = field(default_factory=dict)    # symbol -> [list names]
    suspended: set = field(default_factory=set)
    corporate_actions: list = field(default_factory=list)
    board_meetings: list = field(default_factory=list)

    @property
    def buys_allowed(self) -> bool:
        return self.ok


def load(refdata_dir: str, trade_date: date) -> Reference:
    path = os.path.join(refdata_dir, f"reference_snapshot_{trade_date.isoformat()}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            snap = json.load(fh)
    except FileNotFoundError:
        return Reference(trade_date, False, f"no reference snapshot for {trade_date} ({path})")
    except (OSError, ValueError) as e:
        return Reference(trade_date, False, f"reference snapshot unreadable: {e}")
    meta = snap.get("meta") or {}
    if meta.get("version") != SUPPORTED_SNAPSHOT_VERSION:
        return Reference(trade_date, False, f"unknown snapshot version {meta.get('version')!r}")
    if meta.get("trade_date") != trade_date.isoformat():
        return Reference(trade_date, False, f"snapshot is for {meta.get('trade_date')}, not {trade_date}")
    data = snap.get("data") or {}
    ref = Reference(trade_date, bool(meta.get("complete")), eod_date=meta.get("eod_date"),
                    failed=list(meta.get("failed") or []))
    if not ref.ok:
        ref.reason = f"reference snapshot incomplete: failed {ref.failed}"
    for r in data.get("equity_list") or []:
        ref.master[r["isin"]] = {"symbol": r["symbol"], "series": r.get("series"), "name": r.get("name")}
        ref.by_symbol[r["symbol"]] = r["isin"]
    ref.eod = {r["symbol"]: r for r in data.get("bhavcopy") or []}
    ref.high_52w = {r["symbol"]: r.get("high_52w") for r in data.get("high_low_52w") or [] if r.get("series") == "EQ"}
    ref.bands = {(r["symbol"], r["series"]): r.get("band_pct") for r in data.get("price_bands") or []}
    for name in ("asm", "gsm", "esm"):
        for r in data.get(name) or []:
            ref.surveillance.setdefault(r["symbol"], []).append(name.upper())
    ref.suspended = {r["symbol"] for r in data.get("suspended") or []}
    ref.corporate_actions = list(data.get("corporate_actions") or [])
    ref.board_meetings = list(data.get("board_meetings") or [])
    return ref


def master_loader(refdata_dir: str, clock):
    """For watchlist intake: today's instrument master, or the newest snapshot within 7 days.
    Returns None when nothing usable exists (check stays pending)."""
    def _load():
        today = clock.today()
        for back in range(0, 8):
            d = date.fromordinal(today.toordinal() - back)
            ref = load(refdata_dir, d)
            if ref.master and "equity_list" not in ref.failed:
                return ref.master
        return None
    return _load
