"""A3 Market data - read-only broker (OpenAlgo) + nse_data reference snapshot.

Per ISIN (market_snapshot contract, MULTI_AGENT_BUILD_PLAN section 4):
  prev_close, ltp, open, close_official, upper_circuit, lower_circuit,
  high_52w_src1 (max daily high over the last 252 sessions from OpenAlgo daily candles),
  high_52w_src2 (NSE corporate-action-adjusted 52w high from nse_data), candles_count,
  median_traded_value_20d, quote_ts, issues[]   + nifty50_chg_pct, india_vix.

Failures never abort the whole run: the affected ISIN gets an `issues` entry and fails E5
(the engine decides; this module only measures). Daily candles are cached in the DB and
topped up, so each day needs only a short history call per symbol.
"""
from __future__ import annotations

import json
import statistics
from datetime import date, timedelta

from ..broker.base import BrokerError

CACHE_DDL = """CREATE TABLE IF NOT EXISTS candles(symbol TEXT, date TEXT, open REAL, high REAL, low REAL,
  close REAL, volume REAL, PRIMARY KEY(symbol, date));"""


class MarketData:
    def __init__(self, db, broker, params: dict, calendar):
        self.db, self.b, self.p, self.cal = db, broker, params, calendar
        self.db.conn.executescript(CACHE_DDL)

    # ----------------------------------------------------------- candles --
    def candles(self, symbol: str, eod: date) -> list[dict]:
        """Daily candles up to and including `eod` (cached; top-up from the last cached date)."""
        last = self.db.one("SELECT MAX(date) d FROM candles WHERE symbol=?", symbol)["d"]
        start = (date.fromisoformat(last) - timedelta(days=5) if last
                 else eod - timedelta(days=self.p["data"]["history_calendar_days"]))
        if not last or last < eod.isoformat():
            rows = self.b.history_daily(symbol, start.isoformat(), eod.isoformat())
            with self.db.tx():
                for c in rows:
                    if c["date"] <= eod.isoformat():
                        self.db.x("INSERT OR REPLACE INTO candles VALUES(?,?,?,?,?,?,?)", symbol, c["date"],
                                  c["open"], c["high"], c["low"], c["close"], c["volume"])
        cutoff = (eod - timedelta(days=self.p["data"]["history_calendar_days"])).isoformat()
        return [dict(r) for r in self.db.q("SELECT * FROM candles WHERE symbol=? AND date>? AND date<=? ORDER BY date",
                                           symbol, cutoff, eod.isoformat())]

    def invalidate(self, symbol: str) -> None:
        """Drop cached candles (after a split/bonus the broker returns re-adjusted history)."""
        self.db.x("DELETE FROM candles WHERE symbol=?", symbol)

    # ---------------------------------------------------------- snapshot --
    def snapshot(self, items: list[dict], ref, run_kind: str, today: date) -> dict:
        """items: [{isin, symbol}] (watchlist + managed). ref: agents.reference.Reference."""
        eod = self.cal.prev_trading_day(today)
        need = self.p["data"]["min_candles"]
        out = {"run": run_kind, "trade_date": today.isoformat(), "eod_date": eod.isoformat(), "isins": {},
               "nifty50_chg_pct": None, "india_vix": None, "issues": []}
        symbols = sorted({it["symbol"] for it in items})
        quotes = {}
        try:
            quotes = self.b.quotes(symbols)
        except BrokerError as e:
            out["issues"].append(f"quotes failed: {e}")
        for it in items:
            sym, isin = it["symbol"], it["isin"]
            s = {"symbol": sym, "isin": isin, "issues": []}
            q = quotes.get(sym) or {}
            s.update(ltp=q.get("ltp"), open=q.get("open"), quote_prev_close=q.get("prev_close"),
                     upper_circuit=q.get("upper_circuit"), lower_circuit=q.get("lower_circuit"))
            if not q:
                s["issues"].append("no quote")
            eod_row = (ref.eod.get(sym) if ref else None) or {}
            s["close_official"] = eod_row.get("close")               # NSE bhavcopy close for eod_date
            try:
                cs = self.candles(sym, eod)
            except BrokerError as e:
                cs = []
                s["issues"].append(f"history failed: {e}")
            window = cs[-need:]
            s["candles_count"] = len(cs)
            s["last_candle_date"] = cs[-1]["date"] if cs else None
            s["high_52w_src1"] = max((c["high"] for c in window), default=None) if len(cs) >= need else None
            s["high_52w_src2"] = ref.high_52w.get(sym) if ref else None
            tv = [c["close"] * c["volume"] for c in cs[-20:] if c["close"] and c["volume"]]
            s["median_traded_value_20d"] = statistics.median(tv) if len(tv) == 20 else None
            s["prev_close"] = cs[-1]["close"] if cs and cs[-1]["date"] == eod.isoformat() else None
            if len(cs) < need:
                s["issues"].append(f"only {len(cs)} daily candles (< {need})")
            if cs and cs[-1]["date"] != eod.isoformat():
                s["issues"].append(f"last candle {cs[-1]['date']} != previous session {eod}")
            # P29 cross-checks (measured here; enforced as E5 by the engine)
            h1, h2 = s["high_52w_src1"], s["high_52w_src2"]
            s["high_52w_xcheck"] = (abs(h1 - h2) / h2 <= self.p["data"]["high_52w_xcheck_tol"]) if h1 and h2 else None
            pc, oc = s["prev_close"], s["close_official"]
            s["close_xcheck"] = (abs(pc - oc) / oc <= self.p["data"]["ltp_xcheck_tol"]) if pc and oc else None
            if s["high_52w_xcheck"] is False:
                s["issues"].append(f"52w high mismatch: broker {h1} vs NSE {h2}")
            if s["close_xcheck"] is False:
                s["issues"].append(f"close mismatch: broker {pc} vs NSE {oc}")
            out["isins"][isin] = s
        mg = self.p["market_gate"]
        try:
            iq = self.b.quotes([mg["nifty_symbol"], mg["vix_symbol"]], exchange=mg["index_exchange"])
            n = iq.get(mg["nifty_symbol"]) or {}
            if n.get("ltp") and n.get("prev_close"):
                out["nifty50_chg_pct"] = n["ltp"] / n["prev_close"] - 1
            out["india_vix"] = (iq.get(mg["vix_symbol"]) or {}).get("ltp")
        except BrokerError as e:
            out["issues"].append(f"index quotes failed: {e}")
        if out["nifty50_chg_pct"] is None or out["india_vix"] is None:
            out["issues"].append("Nifty 50 / India VIX unavailable (market gate P25 cannot pass)")
        return out


def dumps(snap: dict) -> str:
    return json.dumps(snap, default=str)
