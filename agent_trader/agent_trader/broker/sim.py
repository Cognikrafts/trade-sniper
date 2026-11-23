"""Deterministic in-memory broker for tests and local dry runs (BROKER=sim).

State is explicit and mutable by tests: cash, holdings {symbol: qty}, quotes {symbol: quote},
history {symbol: [candles]}, ticks {symbol: tick}. Orders: LIMIT BUY fills when ltp <= limit,
SELL when ltp >= limit, on `match()` (call it to simulate the exchange). Failure switches
let tests exercise the error paths (session down, auth 403, maybe_placed, rejections).
"""
from __future__ import annotations

import itertools

from .base import BrokerBase, BrokerError, PlaceResult


class SimBroker(BrokerBase):
    def __init__(self, cash: float = 0.0, analyzer: bool = True):
        self.cash = float(cash)
        self.analyzer = analyzer
        self.holdings_qty: dict[str, int] = {}
        self.quote: dict[str, dict] = {}
        self.history: dict[str, list[dict]] = {}
        self.ticks: dict[str, float] = {}
        self.orders: list[dict] = []
        self.trades: list[dict] = []
        self.session = True
        self.fail: dict[str, BrokerError] = {}         # method -> error to raise
        self.reject_next: list[str] = []               # broker messages for the next placements
        self.calls: list[str] = []
        self._ids = itertools.count(1)

    def _hit(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    # ---- read ----
    def session_ok(self):
        self._hit("session_ok")
        return (True, "") if self.session else (False, "funds: HTTP 403 session expired - login required")

    def analyzer_mode(self):
        self._hit("analyzer_mode")
        return self.analyzer

    def funds(self):
        self._hit("funds")
        return {"available_cash": self.cash}

    def holdings(self):
        self._hit("holdings")
        return [{"symbol": s, "exchange": "NSE", "product": "CNC", "quantity": q}
                for s, q in sorted(self.holdings_qty.items()) if q]

    def orderbook(self):
        self._hit("orderbook")
        return [dict(o) for o in self.orders]

    def tradebook(self):
        self._hit("tradebook")
        return [dict(t) for t in self.trades]

    def order_status(self, order_id, tag="DIPREC_IN_v1"):
        self._hit("order_status")
        for o in self.orders:
            if o["order_id"] == order_id:
                return dict(o, avg_price=o.get("avg_price", 0.0))
        raise BrokerError(f"order {order_id} not found", kind="not_found")

    def quotes(self, symbols, exchange="NSE"):
        self._hit("quotes")
        return {s: dict(self.quote[s]) for s in symbols if s in self.quote}

    def history_daily(self, symbol, start, end, exchange="NSE"):
        self._hit("history_daily")
        return [c for c in self.history.get(symbol, []) if start <= c["date"] <= end]

    def instrument(self, symbol, exchange="NSE"):
        self._hit("instrument")
        return {"tick_size": self.ticks.get(symbol, 0.05), "lotsize": 1}

    # ---- order ----
    def place_limit_order(self, symbol, side, qty, price, tag):
        self._hit("place_limit_order")
        if self.reject_next:
            msg = self.reject_next.pop(0)
            return PlaceResult(False, None, "REJECTED", msg)
        oid = f"SIM{next(self._ids):06d}"
        self.orders.append({"order_id": oid, "symbol": symbol, "side": side, "qty": int(qty), "price": float(price),
                            "status": "OPEN", "product": "CNC", "pricetype": "LIMIT", "tag": tag, "filled": 0})
        return PlaceResult(True, oid, "PLACED", "success", "analyze" if self.analyzer else None)

    def cancel_order(self, order_id, tag):
        self._hit("cancel_order")
        for o in self.orders:
            if o["order_id"] == order_id and o["status"] == "OPEN":
                o["status"] = "CANCELLED"
                return True, "success"
        return False, f"order {order_id} not open"

    # ---- exchange simulation ----
    def match(self, partial: dict[str, int] | None = None):
        """Fill open orders whose limit is marketable at the current ltp. partial={order_id: qty}."""
        for o in self.orders:
            if o["status"] != "OPEN":
                continue
            q = self.quote.get(o["symbol"]) or {}
            ltp = q.get("ltp")
            if ltp is None or (o["side"] == "BUY" and ltp > o["price"]) or (o["side"] == "SELL" and ltp < o["price"]):
                continue
            qty = min(o["qty"], (partial or {}).get(o["order_id"], o["qty"]))
            px = min(ltp, o["price"]) if o["side"] == "BUY" else max(ltp, o["price"])
            self.trades.append({"order_id": o["order_id"], "trade_id": f"T{o['order_id']}-{len(self.trades)}",
                                "symbol": o["symbol"], "side": o["side"], "qty": qty, "price": px, "product": "CNC",
                                "ts": "10:00:00"})
            sign = 1 if o["side"] == "BUY" else -1
            self.holdings_qty[o["symbol"]] = self.holdings_qty.get(o["symbol"], 0) + sign * qty
            self.cash -= sign * qty * px
            o["filled"] = qty
            o["avg_price"] = px
            o["status"] = "COMPLETE" if qty == o["qty"] else "OPEN"

    def expire_day(self):
        for o in self.orders:
            if o["status"] == "OPEN":
                o["status"] = "CANCELLED"

    def new_day(self):
        """Broker order book and trade book hold today's entries only."""
        self.expire_day()
        self.orders, self.trades = [], []
