"""SQLite state + point-in-time fact store. Port the SQL to Postgres when you scale up."""
from __future__ import annotations
import json
import os
import sqlite3
from datetime import date, datetime

from .timeutil import to_ist

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS companies(
  symbol TEXT PRIMARY KEY, isin TEXT, bse_code TEXT, name TEXT,
  fy_end_month INTEGER DEFAULT 3, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS events(
  symbol TEXT, period_end TEXT, status TEXT, meeting_date TEXT, expected_date TEXT,
  deadline TEXT, next_poll_at TEXT, partial_since TEXT, last_change TEXT, note TEXT,
  PRIMARY KEY(symbol, period_end));
CREATE INDEX IF NOT EXISTS ix_events_poll ON events(next_poll_at);
CREATE TABLE IF NOT EXISTS filings(
  filing_key TEXT PRIMARY KEY, source TEXT, symbol TEXT, period_end TEXT, basis TEXT,
  filed_at TEXT, filed_at_estimated INTEGER, xbrl_url TEXT, pdf_url TEXT, is_revision INTEGER,
  source_filing_id TEXT, raw_sha TEXT, status TEXT, attempts INTEGER DEFAULT 0,
  last_error TEXT, parser TEXT, discovered_at TEXT, meta TEXT);
CREATE INDEX IF NOT EXISTS ix_filings_status ON filings(status);
CREATE TABLE IF NOT EXISTS facts(
  filing_key TEXT, symbol TEXT, period_end TEXT, basis TEXT, concept TEXT, period_type TEXT,
  value REAL, available_at TEXT, usable_from TEXT, version INTEGER, ingested_at TEXT,
  PRIMARY KEY(filing_key, concept, period_type));
CREATE INDEX IF NOT EXISTS ix_facts_lookup ON facts(symbol, period_end, concept);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, level TEXT, code TEXT, symbol TEXT,
  period_end TEXT, message TEXT, dedupe_key TEXT UNIQUE);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS source_health(ts TEXT, source TEXT, op TEXT, ok INTEGER, detail TEXT);
CREATE TABLE IF NOT EXISTS scores(
  symbol TEXT, period_end TEXT, basis TEXT, usable_from TEXT, computed_at TEXT, is_financial INTEGER,
  f_score INTEGER, f_tests INTEGER, z_score REAL, z_zone TEXT, z_original REAL,
  m_score REAL, m_model TEXT, m_flag INTEGER, detail TEXT,
  PRIMARY KEY(symbol, period_end, usable_from));
CREATE INDEX IF NOT EXISTS ix_scores_lookup ON scores(usable_from, symbol);
CREATE TABLE IF NOT EXISTS market_caps(
  symbol TEXT, as_of TEXT, market_cap REAL, PRIMARY KEY(symbol, as_of));
CREATE TABLE IF NOT EXISTS metrics(
  symbol TEXT, period_end TEXT, basis TEXT, usable_from TEXT, computed_at TEXT, is_financial INTEGER,
  roe REAL, roic REAL, gross_profitability REAL, gross_margin REAL, operating_margin REAL,
  net_margin REAL, margin_stability REAL, margin_std REAL, accruals_ratio REAL,
  revenue_growth REAL, eps_growth REAL, revenue_cagr_3y REAL, fcf REAL, net_debt REAL, ebitda REAL,
  book_equity REAL, shares REAL, eps_ttm REAL, dcf_value REAL, dcf_per_share REAL, detail TEXT,
  net_profit_ttm REAL, revenue_ttm REAL,
  PRIMARY KEY(symbol, period_end, usable_from));
CREATE INDEX IF NOT EXISTS ix_metrics_lookup ON metrics(usable_from, symbol);
CREATE TABLE IF NOT EXISTS estimates(
  symbol TEXT, as_of TEXT, fiscal_period TEXT, eps_estimate REAL, revenue_estimate REAL, source TEXT,
  PRIMARY KEY(symbol, as_of, fiscal_period));
CREATE TABLE IF NOT EXISTS prices(
  symbol TEXT, date TEXT, close REAL, traded_value REAL, source TEXT,
  PRIMARY KEY(symbol, date));
CREATE INDEX IF NOT EXISTS ix_prices_date ON prices(date);
CREATE TABLE IF NOT EXISTS price_files(
  path TEXT PRIMARY KEY, sha TEXT, rows INTEGER, loaded_at TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS rank_scores(
  as_of TEXT, symbol TEXT,
  earnings_yield REAL, roe REAL, momentum REAL, avg_traded_value REAL, market_cap REAL,
  market_cap_source TEXT,
  value_score REAL, quality_score REAL, momentum_score REAL, total_score REAL,
  rank INTEGER, reason TEXT, action TEXT, in_portfolio INTEGER,
  config_hash TEXT, computed_at TEXT,
  PRIMARY KEY(as_of, symbol, config_hash));
CREATE INDEX IF NOT EXISTS ix_rank_hash ON rank_scores(config_hash, as_of);
"""

RANK_COLUMNS = ("as_of", "symbol", "earnings_yield", "roe", "momentum", "avg_traded_value", "market_cap",
                "market_cap_source", "value_score", "quality_score", "momentum_score", "total_score",
                "rank", "reason", "action", "in_portfolio", "config_hash", "computed_at")

METRIC_COLUMNS = ("roe", "roic", "gross_profitability", "gross_margin", "operating_margin", "net_margin",
                  "margin_stability", "margin_std", "accruals_ratio", "revenue_growth", "eps_growth",
                  "revenue_cagr_3y", "fcf", "net_debt", "ebitda", "book_equity", "shares", "eps_ttm",
                  "dcf_value", "dcf_per_share", "net_profit_ttm", "revenue_ttm")

# Columns added after the first release: (table, column, DDL type). Applied idempotently on open,
# so existing databases are upgraded in place.
MIGRATIONS = [
    ("events", "filed_since", "TEXT"),                      # when the event entered FILED
    ("filings", "parse_attempts", "INTEGER DEFAULT 0"),     # separate from download `attempts`
    ("filings", "next_attempt_at", "TEXT"),                 # download retry schedule (backoff)
    ("metrics", "net_profit_ttm", "REAL"),                  # owners' TTM profit (P/E denominator)
    ("metrics", "revenue_ttm", "REAL"),
]

# Filing statuses that can still lead to parsed facts.
LIVE_FILING_STATUSES = ("DISCOVERED", "DOWNLOADED", "AWAITING_XBRL")


def iso(v):
    if v is None:
        return None
    if isinstance(v, datetime):
        return to_ist(v).isoformat(timespec="seconds")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def to_dt(s):
    return datetime.fromisoformat(s) if s else None


def to_d(s):
    return date.fromisoformat(s) if s else None


class Store:
    def __init__(self, path: str):
        if path != ":memory:":
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self):
        with self.conn:
            for table, col, ddl in MIGRATIONS:
                cols = {r["name"] for r in self.conn.execute(f"PRAGMA table_info({table})")}
                if col not in cols:
                    self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
            self.conn.execute("CREATE INDEX IF NOT EXISTS ix_filings_symbol ON filings(symbol, status)")

    # ---------- companies ----------
    def upsert_company(self, symbol, isin=None, bse_code=None, name=None, fy_end_month=3, active=1):
        with self.conn:
            self.conn.execute(
                "INSERT INTO companies(symbol,isin,bse_code,name,fy_end_month,active) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(symbol) DO UPDATE SET isin=excluded.isin,bse_code=excluded.bse_code,"
                "name=excluded.name,fy_end_month=excluded.fy_end_month,active=excluded.active",
                (symbol.upper(), isin, bse_code, name, int(fy_end_month or 3), int(active)))

    def companies(self):
        return self.conn.execute("SELECT * FROM companies WHERE active=1").fetchall()

    def company(self, symbol):
        return self.conn.execute("SELECT * FROM companies WHERE symbol=?", (symbol,)).fetchone()

    def symbol_for_bse_code(self, code):
        r = self.conn.execute("SELECT symbol FROM companies WHERE bse_code=?", (str(code),)).fetchone()
        return r["symbol"] if r else None

    # ---------- events ----------
    def get_event(self, symbol, period_end):
        return self.conn.execute("SELECT * FROM events WHERE symbol=? AND period_end=?",
                                 (symbol, iso(period_end))).fetchone()

    def latest_event(self, symbol):
        return self.conn.execute("SELECT * FROM events WHERE symbol=? ORDER BY period_end DESC LIMIT 1",
                                 (symbol,)).fetchone()

    def create_event(self, symbol, period_end, deadline, status, next_poll_at, expected_date=None, now=None):
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO events(symbol,period_end,status,deadline,next_poll_at,expected_date,last_change)"
                " VALUES(?,?,?,?,?,?,?)",
                (symbol, iso(period_end), status, iso(deadline), iso(next_poll_at), iso(expected_date), iso(now)))
        return cur.rowcount == 1

    def update_event(self, symbol, period_end, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.conn:
            self.conn.execute(f"UPDATE events SET {cols} WHERE symbol=? AND period_end=?",
                              [iso(v) for v in fields.values()] + [symbol, iso(period_end)])

    def events(self, statuses=None):
        if statuses:
            q = ",".join("?" * len(statuses))
            return self.conn.execute(f"SELECT * FROM events WHERE status IN ({q})", list(statuses)).fetchall()
        return self.conn.execute("SELECT * FROM events").fetchall()

    def any_poll_due(self, now) -> bool:
        return self.conn.execute("SELECT 1 FROM events WHERE next_poll_at IS NOT NULL AND next_poll_at<=? LIMIT 1",
                                 (iso(now),)).fetchone() is not None

    def meetings_between(self, from_d, to_d_excl) -> int:
        """Universe events with a board meeting in [from_d, to_d_excl)."""
        return self.conn.execute(
            "SELECT COUNT(*) c FROM events WHERE meeting_date>=? AND meeting_date<?",
            (iso(from_d), iso(to_d_excl))).fetchone()["c"]

    def next_poll_time(self):
        r = self.conn.execute("SELECT MIN(next_poll_at) m FROM events WHERE next_poll_at IS NOT NULL").fetchone()
        return to_dt(r["m"]) if r and r["m"] else None

    # ---------- filings ----------
    def insert_filing(self, f, now) -> str | None:
        """Insert a newly seen filing, or enrich a known one.

        Returns "new" (first sighting), "xbrl" (known filing whose XBRL link has just appeared;
        it is put back to DISCOVERED so it gets downloaded) or None (nothing changed)."""
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO filings(filing_key,source,symbol,period_end,basis,filed_at,filed_at_estimated,"
                "xbrl_url,pdf_url,is_revision,source_filing_id,status,discovered_at,meta)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (f.key, f.source, f.symbol, iso(f.period_end), f.basis, iso(f.filed_at), int(f.filed_at_estimated),
                 f.xbrl_url, f.pdf_url, int(f.is_revision), f.source_filing_id, "DISCOVERED", iso(now),
                 json.dumps(f.meta, default=str)[:4000]))
            if cur.rowcount == 1:
                return "new"
            old = self.conn.execute("SELECT * FROM filings WHERE filing_key=?", (f.key,)).fetchone()
            upd = {}
            # Listing metadata often fills in over time: only ever fill gaps, never overwrite.
            for col, val in (("pdf_url", f.pdf_url), ("period_end", iso(f.period_end)), ("basis", f.basis)):
                if val and not old[col]:
                    upd[col] = val
            if old["filed_at_estimated"] and not f.filed_at_estimated:
                upd.update(filed_at=iso(f.filed_at), filed_at_estimated=0)
            upgraded = bool(f.xbrl_url and not old["xbrl_url"])
            if upgraded:
                upd["xbrl_url"] = f.xbrl_url
                if old["status"] in ("AWAITING_XBRL", "SUPERSEDED"):
                    upd.update(status="DISCOVERED", attempts=0, next_attempt_at=None, last_error=None)
            if upd:
                cols = ", ".join(f"{k}=?" for k in upd)
                self.conn.execute(f"UPDATE filings SET {cols} WHERE filing_key=?", [*upd.values(), f.key])
        return "xbrl" if upgraded and upd.get("status") == "DISCOVERED" else None

    def filing(self, key):
        return self.conn.execute("SELECT * FROM filings WHERE filing_key=?", (key,)).fetchone()

    def filings_by_status(self, *statuses):
        q = ",".join("?" * len(statuses))
        return self.conn.execute(f"SELECT * FROM filings WHERE status IN ({q}) ORDER BY filed_at",
                                 list(statuses)).fetchall()

    def update_filing(self, key, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.conn:
            self.conn.execute(f"UPDATE filings SET {cols} WHERE filing_key=?",
                              [iso(v) for v in fields.values()] + [key])

    def filings_due_download(self, now):
        """DISCOVERED filings whose retry time (if any) has come."""
        return self.conn.execute(
            "SELECT * FROM filings WHERE status='DISCOVERED' AND (next_attempt_at IS NULL OR next_attempt_at<=?) "
            "ORDER BY filed_at", (iso(now),)).fetchall()

    def live_filings(self, symbol):
        q = ",".join("?" * len(LIVE_FILING_STATUSES))
        return self.conn.execute(f"SELECT * FROM filings WHERE symbol=? AND status IN ({q})",
                                 [symbol, *LIVE_FILING_STATUSES]).fetchall()

    def bump_attempts(self, key, error, column="attempts") -> int:
        """Increment a retry counter: `attempts` (download) or `parse_attempts` (parse)."""
        if column not in ("attempts", "parse_attempts"):
            raise ValueError(column)
        with self.conn:
            self.conn.execute(f"UPDATE filings SET {column}=COALESCE({column},0)+1, last_error=? WHERE filing_key=?",
                              (str(error)[:1000], key))
        return self.filing(key)[column]

    def count_prior_versions(self, symbol, period_end, basis, filed_at, exclude_key) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) c FROM filings WHERE symbol=? AND period_end=? AND basis=? AND status='PARSED' "
            "AND filed_at<=? AND filing_key<>?",
            (symbol, iso(period_end), basis, iso(filed_at), exclude_key)).fetchone()["c"]

    def supersede_awaiting(self, symbol):
        with self.conn:
            self.conn.execute("UPDATE filings SET status='SUPERSEDED' WHERE symbol=? AND status='AWAITING_XBRL'",
                              (symbol,))

    def historical_lags(self, symbol, period_month):
        """Days from period end to filing, for past filings of the same quarter-of-year."""
        rows = self.conn.execute(
            "SELECT period_end, filed_at FROM filings WHERE symbol=? AND status='PARSED' AND period_end IS NOT NULL",
            (symbol,)).fetchall()
        return [(to_dt(r["filed_at"]).date() - to_d(r["period_end"])).days for r in rows
                if to_d(r["period_end"]).month == period_month]

    # ---------- facts ----------
    def replace_facts(self, filing_key, rows):
        with self.conn:
            self.conn.execute("DELETE FROM facts WHERE filing_key=?", (filing_key,))
            self.conn.executemany("INSERT INTO facts VALUES(?,?,?,?,?,?,?,?,?,?,?)", rows)

    def latest_values(self, symbol, period_end, basis):
        rows = self.conn.execute(
            "SELECT concept, period_type, value FROM facts WHERE symbol=? AND period_end=? AND basis=? "
            "ORDER BY version", (symbol, iso(period_end), basis)).fetchall()
        return {(r["concept"], r["period_type"]): r["value"] for r in rows}

    def symbols_with_facts(self):
        return [r["symbol"] for r in self.conn.execute("SELECT DISTINCT symbol FROM facts ORDER BY symbol")]

    def facts_for(self, symbol):
        return self.conn.execute("SELECT * FROM facts WHERE symbol=?", (symbol,)).fetchall()

    # ---------- scores ----------
    def replace_scores(self, symbol, rows):
        """Replace all score rows of `symbol` (scores are derived data: always rebuilt in full)."""
        with self.conn:
            self.conn.execute("DELETE FROM scores WHERE symbol=?", (symbol,))
            self.conn.executemany("INSERT INTO scores VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)

    def replace_metrics(self, symbol, rows):
        """Replace all metric rows of `symbol` (derived data: always rebuilt in full).
        Each row: (symbol, period_end, basis, usable_from, computed_at, is_financial,
        *METRIC_COLUMNS, detail_json)."""
        cols = ("symbol", "period_end", "basis", "usable_from", "computed_at", "is_financial",
                *METRIC_COLUMNS, "detail")
        with self.conn:
            self.conn.execute("DELETE FROM metrics WHERE symbol=?", (symbol,))
            self.conn.executemany(f"INSERT INTO metrics({','.join(cols)}) VALUES({','.join('?' * len(cols))})",
                                  rows)

    def upsert_estimate(self, symbol, as_of, fiscal_period, eps_estimate=None, revenue_estimate=None, source=""):
        with self.conn:
            self.conn.execute(
                "INSERT INTO estimates(symbol,as_of,fiscal_period,eps_estimate,revenue_estimate,source) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(symbol,as_of,fiscal_period) DO UPDATE SET "
                "eps_estimate=excluded.eps_estimate, revenue_estimate=excluded.revenue_estimate, "
                "source=excluded.source",
                (symbol.upper(), iso(as_of), str(fiscal_period), eps_estimate, revenue_estimate, source))

    def upsert_market_cap(self, symbol, as_of, market_cap):
        with self.conn:
            self.conn.execute(
                "INSERT INTO market_caps(symbol,as_of,market_cap) VALUES(?,?,?) "
                "ON CONFLICT(symbol,as_of) DO UPDATE SET market_cap=excluded.market_cap",
                (symbol.upper(), iso(as_of), float(market_cap)))

    def market_cap_at(self, symbol, period_end, max_age_days=31):
        """Market cap on or shortly before `period_end` (for the original Altman Z)."""
        r = self.conn.execute(
            "SELECT market_cap, as_of FROM market_caps WHERE symbol=? AND as_of<=? ORDER BY as_of DESC LIMIT 1",
            (symbol, iso(period_end))).fetchone()
        if not r:
            return None
        pe = period_end if isinstance(period_end, date) else to_d(period_end)
        return r["market_cap"] if (pe - to_d(r["as_of"])).days <= max_age_days else None

    # ---------- prices / ranks ----------
    def upsert_prices(self, rows, source=""):
        """rows: iterable of (symbol, date_iso, close, traded_value). One transaction."""
        with self.conn:
            self.conn.executemany(
                "INSERT INTO prices(symbol,date,close,traded_value,source) VALUES(?,?,?,?,?) "
                "ON CONFLICT(symbol,date) DO UPDATE SET close=excluded.close, "
                "traded_value=excluded.traded_value, source=excluded.source",
                [(s, d, c, tv, source) for s, d, c, tv in rows])

    def latest_price_date(self, exclude_symbol=None):
        q, p = "SELECT MAX(date) m FROM prices", ()
        if exclude_symbol:
            q, p = q + " WHERE symbol<>?", (exclude_symbol,)
        r = self.conn.execute(q, p).fetchone()
        return to_d(r["m"]) if r and r["m"] else None

    def price_file(self, path):
        return self.conn.execute("SELECT * FROM price_files WHERE path=?", (path,)).fetchone()

    def record_price_file(self, path, sha, rows, loaded_at, error=None):
        with self.conn:
            self.conn.execute(
                "INSERT INTO price_files(path,sha,rows,loaded_at,error) VALUES(?,?,?,?,?) "
                "ON CONFLICT(path) DO UPDATE SET sha=excluded.sha, rows=excluded.rows, "
                "loaded_at=excluded.loaded_at, error=excluded.error",
                (path, sha, rows, iso(loaded_at), error))

    def save_ranks(self, rows):
        """rows: dicts keyed by RANK_COLUMNS. Replaces the run with the same (as_of, config_hash)."""
        rows = list(rows)
        if not rows:
            return 0
        keys = {(r["as_of"], r["config_hash"]) for r in rows}
        with self.conn:
            for as_of, h in keys:
                self.conn.execute("DELETE FROM rank_scores WHERE as_of=? AND config_hash=?", (as_of, h))
            self.conn.executemany(
                f"INSERT INTO rank_scores({','.join(RANK_COLUMNS)}) VALUES({','.join('?' * len(RANK_COLUMNS))})",
                [tuple(r.get(c) for c in RANK_COLUMNS) for r in rows])
        return len(rows)

    def rank_run_exists(self, as_of, config_hash) -> bool:
        return self.conn.execute("SELECT 1 FROM rank_scores WHERE as_of=? AND config_hash=? LIMIT 1",
                                 (iso(as_of), config_hash)).fetchone() is not None

    def previous_holdings(self, as_of, config_hash) -> set:
        """Symbols held after the latest saved run strictly before `as_of` with the same settings."""
        r = self.conn.execute("SELECT MAX(as_of) m FROM rank_scores WHERE config_hash=? AND as_of<?",
                              (config_hash, iso(as_of))).fetchone()
        if not r or not r["m"]:
            return set()
        return {x["symbol"] for x in self.conn.execute(
            "SELECT symbol FROM rank_scores WHERE config_hash=? AND as_of=? AND in_portfolio=1",
            (config_hash, r["m"]))}

    # ---------- alerts / meta / health ----------
    def insert_alert(self, ts, level, code, symbol, period_end, message, dedupe_key) -> bool:
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO alerts(ts,level,code,symbol,period_end,message,dedupe_key) VALUES(?,?,?,?,?,?,?)",
                (iso(ts), level, code, symbol, iso(period_end), message, dedupe_key))
        return cur.rowcount == 1

    def alerts(self, code=None, limit=100):
        if code:
            return self.conn.execute("SELECT * FROM alerts WHERE code=? ORDER BY id DESC LIMIT ?",
                                     (code, limit)).fetchall()
        return self.conn.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (limit,)).fetchall()

    def get_meta(self, key):
        r = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r["value"] if r else None

    def set_meta(self, key, value):
        with self.conn:
            self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                              (key, iso(value)))

    def health(self, ts, source, op, ok, detail=""):
        with self.conn:
            self.conn.execute("INSERT INTO source_health VALUES(?,?,?,?,?)",
                              (iso(ts), source, op, int(ok), str(detail)[:500]))

    def status_summary(self):
        ev = self.conn.execute("SELECT period_end, status, COUNT(*) n FROM events GROUP BY 1,2 ORDER BY 1 DESC,2").fetchall()
        fl = self.conn.execute("SELECT status, COUNT(*) n FROM filings GROUP BY 1").fetchall()
        return {"events": [dict(r) for r in ev], "filings": [dict(r) for r in fl]}
