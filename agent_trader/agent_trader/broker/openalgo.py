"""OpenAlgo REST adapter (http://127.0.0.1:5000/api/v1), Zerodha behind it.

Shapes per docs.openalgo.in (v2.0.3.x), checked 2026-11-22:
  /placeorder   -> {"status":"success","orderid":"..."}  (top level, NOT under data)
                   semi-auto -> {"status":"success","mode":"semi_auto","pending_order_id":N}  (NOT placed)
                   analyzer  -> adds "mode":"analyze"
                   HTTP 502  -> reply lost, the order MAY have been placed (never resend blindly)
                   HTTP 429  -> refused before sending (rate limit / broker queue)
  /cancelorder  -> {"status":"success","orderid":"..."}; strategy is required
  /orderbook    -> data.orders[] {orderid,symbol,exchange,action,quantity(str),price,pricetype,product,
                                  order_status(complete|open|pending|rejected|cancelled),timestamp}
                   (no strategy tag, no filled qty)
  /tradebook    -> data[] {orderid,symbol,action,quantity,average_price,timestamp,trade_value,product}
  /orderstatus  -> data {..., average_price (only when complete)}; strategy is required
  /holdings     -> data.holdings[] {symbol,exchange,product,quantity,pnl,pnlpercent}  (no ISIN, no avg, no T1)
  /funds        -> data {availablecash (str), ...}
  /multiquotes  -> results[] {symbol,exchange,data{open,high,low,ltp,prev_close,...}|error}
  /history      -> data[] {timestamp (epoch s), open, high, low, close, volume}
  /symbol       -> data {tick_size, lotsize, ...}
  /analyzer     -> data {analyze_mode: bool, mode: analyze|live}
Every request schema rejects unknown fields with HTTP 400: send exactly the documented fields.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from datetime import datetime

from ..clock import IST
from .base import BrokerBase, BrokerError, PlaceResult

ORDER_STATUS = {"complete": "COMPLETE", "open": "OPEN", "pending": "OPEN", "trigger pending": "OPEN",
                "rejected": "REJECTED", "cancelled": "CANCELLED", "canceled": "CANCELLED"}


def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


class OpenAlgoBroker(BrokerBase):
    def __init__(self, url: str, api_key: str, timeout: float = 15.0, transport=None, sleep=time.sleep):
        # An empty key is allowed at construction (the service must keep running watchlist intake);
        # every call then fails as `auth`, so runs report LOGIN NEEDED and nothing is traded.
        self.url, self.key, self.timeout = url.rstrip("/"), api_key, timeout
        self.transport = transport or self._http
        self.sleep = sleep
        self._tick: dict[str, dict] = {}

    # ---------------------------------------------------------- transport --
    def _http(self, path: str, body: dict) -> tuple[int, dict]:
        req = urllib.request.Request(f"{self.url}/api/v1/{path}", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read() or b"{}")
            except ValueError:
                payload = {"status": "error", "message": f"HTTP {e.code}"}
            return e.code, payload
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            raise BrokerError(f"OpenAlgo unreachable: {e}", kind="error") from e

    def _call(self, path: str, **fields) -> dict:
        if not self.key:
            raise BrokerError("OpenAlgo API key is empty (Secret Manager: trade-sniper-openalgo-api-key)", kind="auth")
        status, payload = self.transport(path, {"apikey": self.key, **fields})
        msg = str(payload.get("message") or payload.get("error") or "")
        if status in (401, 403):
            raise BrokerError(f"{path}: HTTP {status} {msg}", kind="auth", http_status=status, verbatim=msg)
        if status == 429:
            raise BrokerError(f"{path}: HTTP 429 {msg}", kind="rate_limit", http_status=status, verbatim=msg)
        if status == 502 and path == "placeorder":
            raise BrokerError(f"{path}: HTTP 502 {msg}", kind="maybe_placed", http_status=status, verbatim=msg)
        if status == 404:
            raise BrokerError(f"{path}: HTTP 404 {msg}", kind="not_found", http_status=status, verbatim=msg)
        if status >= 400 or payload.get("status") != "success":
            raise BrokerError(f"{path}: HTTP {status} {msg}".strip(), kind="error", http_status=status, verbatim=msg)
        return payload

    # --------------------------------------------------------------- read --
    def session_ok(self) -> tuple[bool, str]:
        try:
            self._call("funds")
            return True, ""
        except BrokerError as e:
            return False, str(e)

    def analyzer_mode(self) -> bool | None:
        d = self._call("analyzer").get("data") or {}
        if "analyze_mode" in d:
            return bool(d["analyze_mode"])
        mode = str(d.get("mode", "")).lower()
        return True if mode == "analyze" else False if mode == "live" else None

    def funds(self) -> dict:
        d = self._call("funds").get("data") or {}
        return {"available_cash": _f(d.get("availablecash")), "raw": d}

    def holdings(self) -> list[dict]:
        d = self._call("holdings").get("data") or {}
        rows = d.get("holdings", []) if isinstance(d, dict) else d
        return [{"symbol": str(h.get("symbol", "")).upper(), "exchange": h.get("exchange"),
                 "product": h.get("product"), "quantity": int(_f(h.get("quantity")))} for h in rows or []]

    def orderbook(self) -> list[dict]:
        d = self._call("orderbook").get("data") or {}
        rows = d.get("orders", []) if isinstance(d, dict) else d
        out = []
        for o in rows or []:
            st = str(o.get("order_status", "")).strip().lower()
            out.append({"order_id": str(o.get("orderid")), "symbol": str(o.get("symbol", "")).upper(),
                        "exchange": o.get("exchange"), "side": str(o.get("action", "")).upper(),
                        "qty": int(_f(o.get("quantity"))), "price": _f(o.get("price")),
                        "pricetype": o.get("pricetype"), "product": o.get("product"),
                        "status": ORDER_STATUS.get(st, st.upper() or "UNKNOWN"), "ts": o.get("timestamp")})
        return out

    def tradebook(self) -> list[dict]:
        rows = self._call("tradebook").get("data") or []
        if isinstance(rows, dict):
            rows = rows.get("trades", [])
        return [{"order_id": str(t.get("orderid")), "trade_id": t.get("tradeid"),
                 "symbol": str(t.get("symbol", "")).upper(), "side": str(t.get("action", "")).upper(),
                 "qty": int(_f(t.get("quantity"))), "price": _f(t.get("average_price")),
                 "product": t.get("product"), "ts": t.get("timestamp")} for t in rows]

    def order_status(self, order_id: str, tag: str = "DIPREC_IN_v1") -> dict:
        d = self._call("orderstatus", orderid=str(order_id), strategy=tag).get("data") or {}
        st = str(d.get("order_status", "")).strip().lower()
        return {"order_id": str(d.get("orderid", order_id)), "status": ORDER_STATUS.get(st, st.upper() or "UNKNOWN"),
                "avg_price": _f(d.get("average_price")), "qty": int(_f(d.get("quantity"))),
                "symbol": str(d.get("symbol", "")).upper(), "side": str(d.get("action", "")).upper()}

    def quotes(self, symbols: list[str], exchange: str = "NSE") -> dict[str, dict]:
        if not symbols:
            return {}
        p = self._call("multiquotes", symbols=[{"symbol": s, "exchange": exchange} for s in symbols])
        out = {}
        for r in p.get("results") or []:
            if "data" not in r:
                continue
            d = r["data"] or {}
            out[str(r.get("symbol", "")).upper()] = {
                "ltp": _f(d.get("ltp"), None), "open": _f(d.get("open"), None), "high": _f(d.get("high"), None),
                "low": _f(d.get("low"), None), "prev_close": _f(d.get("prev_close"), None),
                "volume": _f(d.get("volume"), None),
                # Not in OpenAlgo's common quote contract; some broker mappers add them.
                "upper_circuit": _f(d.get("upper_circuit") or d.get("upper_circuit_limit"), None),
                "lower_circuit": _f(d.get("lower_circuit") or d.get("lower_circuit_limit"), None)}
        return out

    def history_daily(self, symbol: str, start: str, end: str, exchange: str = "NSE") -> list[dict]:
        rows = self._call("history", symbol=symbol, exchange=exchange, interval="D",
                          start_date=start, end_date=end).get("data") or []
        out = []
        for c in rows:
            ts = c.get("timestamp")
            d = (datetime.fromtimestamp(int(ts), IST).date().isoformat() if isinstance(ts, (int, float))
                 else str(ts)[:10])
            out.append({"date": d, "open": _f(c.get("open")), "high": _f(c.get("high")), "low": _f(c.get("low")),
                        "close": _f(c.get("close")), "volume": _f(c.get("volume"))})
        return out

    def instrument(self, symbol: str, exchange: str = "NSE") -> dict:
        key = f"{exchange}:{symbol}"
        if key not in self._tick:
            d = self._call("symbol", symbol=symbol, exchange=exchange).get("data") or {}
            self._tick[key] = {"tick_size": _f(d.get("tick_size"), 0.05) or 0.05, "lotsize": int(_f(d.get("lotsize"), 1)),
                               "brsymbol": d.get("brsymbol")}
        return self._tick[key]

    # -------------------------------------------------------------- order --
    def place_limit_order(self, symbol: str, side: str, qty: int, price: float, tag: str) -> PlaceResult:
        if side not in ("BUY", "SELL") or int(qty) != qty or qty < 1 or price <= 0:
            raise ValueError(f"invalid order {side} {qty} @ {price}")
        try:
            p = self._call("placeorder", strategy=tag, symbol=symbol, action=side, exchange="NSE",
                           pricetype="LIMIT", product="CNC", quantity=str(int(qty)), price=f"{price:.2f}",
                           trigger_price="0", disclosed_quantity="0")
        except BrokerError as e:
            if e.kind == "maybe_placed":
                return PlaceResult(False, None, "UNKNOWN", e.verbatim or str(e))
            if e.kind == "rate_limit":
                return PlaceResult(False, None, "NOT_SENT", e.verbatim or str(e))
            if e.kind == "auth":
                raise
            return PlaceResult(False, None, "REJECTED", e.verbatim or str(e))
        if p.get("mode") == "semi_auto" or p.get("pending_order_id") is not None:
            # queued for manual approval: NOT an order. agent_trader requires Auto mode.
            raise BrokerError("OpenAlgo is in semi-auto mode: order queued in Action Center, not placed "
                              f"(pending_order_id {p.get('pending_order_id')})", kind="semi_auto")
        oid = p.get("orderid")
        if not oid:
            return PlaceResult(False, None, "UNKNOWN", f"success without orderid: {json.dumps(p)[:200]}")
        return PlaceResult(True, str(oid), "PLACED", str(p.get("message") or "success"), p.get("mode"))

    def cancel_order(self, order_id: str, tag: str) -> tuple[bool, str]:
        try:
            p = self._call("cancelorder", orderid=str(order_id), strategy=tag)
            return True, str(p.get("message") or "success")
        except BrokerError as e:
            if e.kind == "auth":
                raise
            return False, e.verbatim or str(e)
