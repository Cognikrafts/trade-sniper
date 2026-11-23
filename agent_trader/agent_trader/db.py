"""SQLite: the source of truth (records, state, runs). WAL, explicit transactions.

Tables
  control          owner CONTROL: strategy_state (ACTIVE/CAUTION/PAUSED/KILL), owner_note
  machine_state    one row per CLOSE (state_seq, written_by, json) - append only (Step 7b, G13)
  runs             run_id (PLAN-YYYY-MM-DD ...), status, timings, result json
  watchlists       every submitted file (version, as_of, status, errors, diff) - append only
  watchlist_items  items of each ACCEPTED version
  positions        managed positions by ISIN (ledger quantities, entry data, status)
  lots             FIFO lots
  orders           every order the strategy placed (intent first, broker id when known)
  fills            trades booked from the broker trade book
  capital_flows    CAPITAL REGISTER (owner rows; CLOSE applies them)
  nav_history      CLOSE NAV per unit, peak, drawdown
  snapshots        exact inputs each run used (replayable)
  incidents        INCIDENT LOG (append only)
  reports          every report text
"""
from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS control(
  id INTEGER PRIMARY KEY CHECK(id = 1), strategy_state TEXT NOT NULL, owner_note TEXT,
  updated_at TEXT, updated_by TEXT);
CREATE TABLE IF NOT EXISTS machine_state(
  state_seq INTEGER PRIMARY KEY, written_by TEXT, written_at TEXT, state_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS runs(
  run_id TEXT PRIMARY KEY, kind TEXT, trade_date TEXT, status TEXT, started_at TEXT,
  finished_at TEXT, result_json TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS watchlists(
  version INTEGER PRIMARY KEY AUTOINCREMENT, as_of TEXT, source TEXT, sha256 TEXT,
  submitted_at TEXT, status TEXT, errors_json TEXT, warnings_json TEXT, diff_json TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS ux_watchlists_sha ON watchlists(sha256);
CREATE TABLE IF NOT EXISTS watchlist_items(
  version INTEGER, isin TEXT, symbol TEXT, sector TEXT, theme TEXT, status TEXT, score REAL,
  pe REAL, pe_basis TEXT, pe_5y_median REAL, pe_data_date TEXT, next_results_date TEXT,
  last_results_date TEXT, note TEXT, PRIMARY KEY(version, isin));
CREATE TABLE IF NOT EXISTS positions(
  isin TEXT PRIMARY KEY, symbol TEXT, sector TEXT, theme TEXT, qty_settled INTEGER DEFAULT 0,
  qty_t1 INTEGER DEFAULT 0, avg_cost REAL DEFAULT 0, first_entry_date TEXT, first_entry_price REAL,
  ref_high_52w_at_entry REAL, topups_used INTEGER DEFAULT 0, last_buy_date TEXT,
  partial_tp_done INTEGER DEFAULT 0, stop_breach_count INTEGER DEFAULT 0, status TEXT DEFAULT 'ACTIVE',
  updated_at TEXT);
CREATE TABLE IF NOT EXISTS lots(
  id INTEGER PRIMARY KEY AUTOINCREMENT, isin TEXT, buy_date TEXT, qty INTEGER, price REAL,
  order_id TEXT);
CREATE TABLE IF NOT EXISTS orders(
  intent_id TEXT PRIMARY KEY, run_id TEXT, trade_date TEXT, isin TEXT, symbol TEXT, side TEXT,
  qty INTEGER, limit_price REAL, rule TEXT, status TEXT, broker_order_id TEXT, filled_qty INTEGER DEFAULT 0,
  avg_price REAL, charges REAL DEFAULT 0, broker_message TEXT, created_at TEXT, updated_at TEXT,
  sector TEXT, theme TEXT, ref_high_52w REAL);
CREATE INDEX IF NOT EXISTS ix_orders_broker ON orders(broker_order_id);
CREATE INDEX IF NOT EXISTS ix_orders_day ON orders(trade_date, isin);
CREATE TABLE IF NOT EXISTS fills(
  fill_key TEXT PRIMARY KEY, broker_order_id TEXT, isin TEXT, side TEXT, qty INTEGER, price REAL,
  trade_date TEXT, booked INTEGER DEFAULT 0, raw_json TEXT);
CREATE TABLE IF NOT EXISTS capital_flows(
  id INTEGER PRIMARY KEY AUTOINCREMENT, requested_date TEXT, kind TEXT, amount REAL, status TEXT,
  applied_date TEXT, nav_per_unit REAL, units REAL, note TEXT);
CREATE TABLE IF NOT EXISTS nav_history(
  trade_date TEXT PRIMARY KEY, total_value REAL, cash REAL, units REAL, nav_per_unit REAL,
  peak_nav_per_unit REAL, drawdown_pct REAL, state TEXT);
CREATE TABLE IF NOT EXISTS snapshots(
  run_id TEXT, kind TEXT, created_at TEXT, data_json TEXT, PRIMARY KEY(run_id, kind));
CREATE TABLE IF NOT EXISTS incidents(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, code TEXT, isin TEXT, message TEXT,
  run_id TEXT, dedupe_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS dividends(
  isin TEXT, ex_date TEXT, symbol TEXT, dps REAL, qty INTEGER, amount REAL, subject TEXT, recorded_at TEXT,
  PRIMARY KEY(isin, ex_date));
CREATE TABLE IF NOT EXISTS ca_events(
  isin TEXT, ex_date TEXT, symbol TEXT, kind TEXT, multiplier REAL, subject TEXT, recorded_at TEXT,
  PRIMARY KEY(isin, ex_date, kind));
CREATE TABLE IF NOT EXISTS reports(
  run_id TEXT PRIMARY KEY, created_at TEXT, headline TEXT, body TEXT);
"""


class DB:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30, isolation_level=None)   # autocommit; tx() for groups
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._depth = 0

    # ------------------------------------------------------------ basics --
    def x(self, sql: str, *args):
        return self.conn.execute(sql, args)

    def q(self, sql: str, *args) -> list[sqlite3.Row]:
        return self.conn.execute(sql, args).fetchall()

    def one(self, sql: str, *args) -> sqlite3.Row | None:
        return self.conn.execute(sql, args).fetchone()

    @contextmanager
    def tx(self):
        """Atomic group of writes (nested calls join the outer transaction)."""
        if self._depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
        self._depth += 1
        try:
            yield self
        except BaseException:
            self._depth -= 1
            if self._depth == 0:
                self.conn.execute("ROLLBACK")
            raise
        self._depth -= 1
        if self._depth == 0:
            self.conn.execute("COMMIT")

    # ------------------------------------------------------------- meta ---
    def get_meta(self, key: str, default=None):
        r = self.one("SELECT value FROM meta WHERE key=?", key)
        return json.loads(r["value"]) if r else default

    def set_meta(self, key: str, value) -> None:
        self.x("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               key, json.dumps(value, default=str))

    # --------------------------------------------------------- snapshots --
    def save_snapshot(self, run_id: str, kind: str, data, now: str) -> None:
        self.x("INSERT OR REPLACE INTO snapshots VALUES(?,?,?,?)", run_id, kind, now, json.dumps(data, default=str))

    def snapshot(self, run_id: str, kind: str):
        r = self.one("SELECT data_json FROM snapshots WHERE run_id=? AND kind=?", run_id, kind)
        return json.loads(r["data_json"]) if r else None
