"""A8 Execution - the ONLY module that holds the order-capable broker (RULEBOOK-IN v1.0 Step 5, G10-G12).

  * order intent is written BEFORE the broker call (crash-safe, no duplicates)
  * one order per ISIN per day: an existing intent for (trade_date, isin, side) blocks a second
  * paper interlock: MODE=PAPER requires OpenAlgo analyzer_mode == True; MODE=LIVE requires False
  * >= order_spacing_sec between orders (G11), no retries (G12), verbatim broker messages
  * 3 rejections in a run -> stop; authorisation/DDPI rejection -> CRITICAL
  * UNKNOWN (reply lost, HTTP 502): never resent; resolved later from the order book
  * KILL: cancel every open strategy order
"""
from __future__ import annotations

import re
import time

from ..broker.base import BrokerError
from ..clock import iso

AUTH_RE = re.compile(r"ddpi|tpin|authori[sz]ation|edis|e-dis|not authori[sz]ed|poa", re.I)


class Execution:
    def __init__(self, db, broker_rw, params, alerts, clock, mode: str, sleep=time.sleep, orders_enabled: bool = True):
        self.db, self.b, self.p, self.alerts, self.clock = db, broker_rw, params, alerts, clock
        self.mode, self.sleep, self.orders_enabled = mode, sleep, orders_enabled
        self.tag = params["strategy_tag"]

    # ---------------------------------------------------------- interlock --
    def interlock(self) -> tuple[bool, str]:
        if not self.orders_enabled:
            return False, "ORDERS_ENABLED is false (shadow mode)"
        ok, why = self.b.session_ok()
        if not ok:
            return False, f"session not active: {why}"
        try:
            am = self.b.analyzer_mode()
        except BrokerError as e:
            return False, f"analyzer status unavailable: {e}"
        if self.mode == "PAPER" and am is not True:
            return False, "MODE=PAPER but OpenAlgo is not in Analyzer mode"
        if self.mode == "LIVE" and am is not False:
            return False, "MODE=LIVE but OpenAlgo is in Analyzer mode (or unknown)"
        return True, ""

    # -------------------------------------------------------------- place --
    def place(self, approved: list[dict], run_id: str, trade_date) -> list[dict]:
        results, rejects = [], 0
        ok, why = self.interlock()
        if not ok:
            self.alerts.incident("CRITICAL" if self.orders_enabled else "INFO", "EXECUTION_BLOCKED", why, run_id=run_id,
                                 send=self.orders_enabled)
            return [{"proposal_id": x["id"], "status": "NOT_SENT", "message": why} for x in approved]
        first = True
        for x in approved:
            intent = f"{trade_date.isoformat()}-{x['side']}-{x['isin']}"
            if self.db.one("SELECT 1 FROM orders WHERE intent_id=?", intent):
                results.append({"proposal_id": x["id"], "status": "DUPLICATE", "message": "intent exists (restart-safe)"})
                continue
            now = iso(self.clock.now())
            self.db.x("INSERT INTO orders(intent_id,run_id,trade_date,isin,symbol,side,qty,limit_price,rule,status,"
                      "created_at,updated_at,sector,theme,ref_high_52w) VALUES(?,?,?,?,?,?,?,?,?,'INTENT',?,?,?,?,?)",
                      intent, run_id, trade_date.isoformat(), x["isin"], x["symbol"], x["side"], x["qty"],
                      x["limit_price"], x["rule"], now, now, x.get("sector"), x.get("theme"), x.get("ref_high_52w"))
            if not first:
                self.sleep(self.p["execution"]["order_spacing_sec"])
            first = False
            try:
                r = self.b.place_limit_order(x["symbol"], x["side"], x["qty"], x["limit_price"], self.tag)
            except BrokerError as e:
                self._update(intent, "NOT_SENT" if e.kind != "semi_auto" else "REJECTED", None, e.verbatim or str(e))
                self.alerts.incident("CRITICAL", "ORDER_ROUTE", f"{x['symbol']}: {e} - stopping this run "
                                     "(no retry, G10/G12)", isin=x["isin"], run_id=run_id)
                results.append({"proposal_id": x["id"], "status": "NOT_SENT", "message": str(e)})
                break
            status = {"PLACED": "PLACED", "REJECTED": "REJECTED", "UNKNOWN": "UNKNOWN"}.get(r.status, "NOT_SENT")
            self._update(intent, status, r.order_id, r.message)
            results.append({"proposal_id": x["id"], "order_id": r.order_id, "status": status,
                            "broker_message_verbatim": r.message, "ts": iso(self.clock.now())})
            if status == "UNKNOWN":
                self.alerts.incident("CRITICAL", "ORDER_UNKNOWN", f"{x['symbol']}: reply lost, order may have been placed "
                                     f"({r.message}). Not resent; reconciling from the order book.", isin=x["isin"],
                                     run_id=run_id)
            if status == "REJECTED":
                rejects += 1
                level = "CRITICAL" if AUTH_RE.search(r.message or "") else "WARN"
                self.alerts.incident(level, "ORDER_REJECTED", f"{x['side']} {x['symbol']} {x['qty']} @ {x['limit_price']}: "
                                     f"{r.message}", isin=x["isin"], run_id=run_id)
                if rejects >= self.p["execution"]["max_rejects_per_run"]:
                    self.alerts.incident("CRITICAL", "REJECT_LIMIT", f"{rejects} rejections in {run_id}: remaining orders "
                                         "not placed (G12)", run_id=run_id)
                    break
        return results

    def _update(self, intent, status, order_id, message):
        self.db.x("UPDATE orders SET status=?, broker_order_id=COALESCE(?, broker_order_id), broker_message=?, "
                  "updated_at=? WHERE intent_id=?", status, order_id, message, iso(self.clock.now()), intent)

    # ---------------------------------------------------- resolve UNKNOWN --
    def resolve_unknown(self, trade_date) -> int:
        """Match lost-reply orders to the broker order book (symbol, side, qty, price, not already ours)."""
        rows = self.db.q("SELECT * FROM orders WHERE trade_date=? AND status='UNKNOWN' AND broker_order_id IS NULL",
                         trade_date.isoformat())
        if not rows:
            return 0
        known = {r["broker_order_id"] for r in self.db.q("SELECT broker_order_id FROM orders WHERE broker_order_id "
                                                          "IS NOT NULL")}
        book = self.b.orderbook()
        n = 0
        for r in rows:
            match = [o for o in book if o["order_id"] not in known and o["symbol"] == r["symbol"] and o["side"] == r["side"]
                     and o["qty"] == r["qty"] and abs(o["price"] - r["limit_price"]) < 0.01]
            if len(match) == 1:
                o = match[0]
                self._update(r["intent_id"], o["status"], o["order_id"], f"resolved from order book: {o['status']}")
                known.add(o["order_id"])
                n += 1
        return n

    # ---------------------------------------------------------------- KILL --
    def cancel_all_open(self, trade_date, run_id: str) -> list[dict]:
        out = []
        rows = self.db.q("SELECT intent_id, broker_order_id, symbol FROM orders WHERE broker_order_id IS NOT NULL AND "
                         "status IN ('PLACED','OPEN','UNKNOWN')")
        try:
            book = {o["order_id"]: o for o in self.b.orderbook()}
        except BrokerError as e:
            self.alerts.incident("CRITICAL", "KILL_FAILED", f"order book unavailable: {e}", run_id=run_id)
            return out
        for r in rows:
            o = book.get(r["broker_order_id"])
            if o and o["status"] != "OPEN":
                self._update(r["intent_id"], o["status"], None, f"order book: {o['status']}")
                continue
            ok, msg = self.b.cancel_order(r["broker_order_id"], self.tag)
            self._update(r["intent_id"], "CANCELLED" if ok else "CANCEL_FAILED", None, msg)
            out.append({"order_id": r["broker_order_id"], "symbol": r["symbol"], "cancelled": ok, "message": msg})
            if not ok:
                self.alerts.incident("CRITICAL", "KILL_CANCEL_FAILED", f"{r['symbol']} {r['broker_order_id']}: {msg}",
                                     run_id=run_id)
        return out
