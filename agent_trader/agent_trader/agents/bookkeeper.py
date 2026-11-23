"""A9 Bookkeeper - fills -> positions/FIFO lots/cash, capital flows -> units, NAV, peak, drawdown.

Only fills of orders the strategy placed (rows in `orders` with a broker_order_id) are booked;
anything else in the trade book is someone else's trade and is reported, never absorbed.
Booking is idempotent: each fill has a stable key and is booked once.

Unitised NAV (Step 2b): units are issued/redeemed at the CLOSE NAV per unit *before* the flow,
so deposits and withdrawals never move NAV per unit. Only CLOSE updates the peak (G2).
"""
from __future__ import annotations

import hashlib
import json
from datetime import date

from ..clock import iso
from ..costs import charges


def fill_key(t: dict, trade_date: date) -> str:
    raw = f"{trade_date}|{t['order_id']}|{t.get('trade_id') or ''}|{t['qty']}|{t['price']}|{t.get('ts') or ''}"
    return hashlib.sha1(raw.encode()).hexdigest()


class Bookkeeper:
    def __init__(self, db, params, alerts, clock):
        self.db, self.p, self.alerts, self.clock = db, params, alerts, clock

    # -------------------------------------------------------------- fills --
    def book_fills(self, tradebook: list[dict], trade_date: date, run_id: str) -> dict:
        ours = {r["broker_order_id"]: dict(r) for r in self.db.q(
            "SELECT * FROM orders WHERE broker_order_id IS NOT NULL AND trade_date=?", trade_date.isoformat())}
        booked, foreign, cash_delta, charges_total, realized = 0, [], 0.0, 0.0, 0.0
        dp_charged = {r["isin"] for r in self.db.q(
            "SELECT DISTINCT isin FROM fills WHERE side='SELL' AND trade_date=? AND booked=1", trade_date.isoformat())}
        with self.db.tx():
            for t in tradebook:
                o = ours.get(t["order_id"])
                if o is None:
                    foreign.append(t)
                    continue
                key = fill_key(t, trade_date)
                if self.db.one("SELECT 1 FROM fills WHERE fill_key=?", key):
                    continue
                qty, px, isin = int(t["qty"]), float(t["price"]), o["isin"]
                if t["side"] != o["side"]:
                    raise BookkeepingError(f"fill side {t['side']} != order side {o['side']} for {t['order_id']}")
                ch = charges(o["side"], qty * px, self.p["costs"], dp_already_charged=isin in dp_charged)
                if o["side"] == "SELL":
                    dp_charged.add(isin)
                self.db.x("INSERT INTO fills VALUES(?,?,?,?,?,?,?,1,?)", key, t["order_id"], isin, o["side"], qty, px,
                          trade_date.isoformat(), json.dumps(t, default=str))
                if o["side"] == "BUY":
                    self._buy(o, qty, px, trade_date)
                    cash_delta -= qty * px + ch
                else:
                    realized += self._sell(o, qty, px, ch, trade_date)
                    cash_delta += qty * px - ch
                charges_total += ch
                filled = self.db.one("SELECT COALESCE(SUM(qty),0) q, SUM(qty*price) v FROM fills WHERE broker_order_id=?",
                                     t["order_id"])
                self.db.x("UPDATE orders SET filled_qty=?, avg_price=?, charges=charges+?, updated_at=? "
                          "WHERE intent_id=?", filled["q"], filled["v"] / filled["q"] if filled["q"] else None, ch,
                          iso(self.clock.now()), o["intent_id"])
                booked += 1
        if foreign:
            self.alerts.incident("WARN", "FOREIGN_TRADES", f"{len(foreign)} trade(s) in the broker trade book were not "
                                 f"placed by the strategy: {[(t['symbol'], t['side'], t['qty']) for t in foreign][:5]}",
                                 run_id=run_id)
        return {"booked": booked, "foreign": len(foreign), "cash_delta": round(cash_delta, 2),
                "charges": round(charges_total, 2), "realized": round(realized, 2)}

    def _buy(self, o, qty, px, d: date):
        pos = self.db.one("SELECT * FROM positions WHERE isin=?", o["isin"])
        self.db.x("INSERT INTO lots(isin,buy_date,qty,price,order_id) VALUES(?,?,?,?,?)", o["isin"], d.isoformat(), qty,
                  px, o["broker_order_id"])
        if pos is None or self._held(o["isin"]) == qty:          # new position (or re-entry after a full exit)
            self.db.x("INSERT OR REPLACE INTO positions(isin,symbol,sector,theme,qty_settled,qty_t1,avg_cost,"
                      "first_entry_date,first_entry_price,ref_high_52w_at_entry,topups_used,last_buy_date,"
                      "partial_tp_done,stop_breach_count,status,updated_at) VALUES(?,?,?,?,0,0,?,?,?,?,0,?,0,0,'ACTIVE',?)",
                      o["isin"], o["symbol"], o.get("sector"), o.get("theme"), px, d.isoformat(), px,
                      o.get("ref_high_52w"), d.isoformat(), iso(self.clock.now()))
        else:
            topup = 1 if o["rule"] == "R4" else 0
            self.db.x("UPDATE positions SET topups_used=topups_used+?, last_buy_date=?, updated_at=? WHERE isin=?",
                      topup, d.isoformat(), iso(self.clock.now()), o["isin"])
        self._refresh_avg(o["isin"])

    def _sell(self, o, qty, px, ch, d: date) -> float:
        remaining, pnl = qty, -ch
        for lot in self.db.q("SELECT * FROM lots WHERE isin=? AND qty>0 ORDER BY buy_date, id", o["isin"]):
            if remaining <= 0:
                break
            take = min(lot["qty"], remaining)
            self.db.x("UPDATE lots SET qty=qty-? WHERE id=?", take, lot["id"])
            pnl += take * (px - lot["price"])
            remaining -= take
        if remaining > 0:
            raise BookkeepingError(f"sold {qty} {o['symbol']} but the ledger holds {qty - remaining}")
        if o["rule"] == "R2b":
            self.db.x("UPDATE positions SET partial_tp_done=1 WHERE isin=?", o["isin"])
        self._refresh_avg(o["isin"])
        return pnl

    def _held(self, isin) -> int:
        return int(self.db.one("SELECT COALESCE(SUM(qty),0) q FROM lots WHERE isin=?", isin)["q"])

    def _refresh_avg(self, isin):
        r = self.db.one("SELECT SUM(qty) q, SUM(qty*price) v FROM lots WHERE isin=? AND qty>0", isin)
        avg = r["v"] / r["q"] if r["q"] else 0.0
        self.db.x("UPDATE positions SET avg_cost=?, status=CASE WHEN ?=0 THEN 'CLOSED' ELSE status END WHERE isin=?",
                  avg, r["q"] or 0, isin)

    # ------------------------------------------------- engine position view --
    def engine_positions(self, cal, today: date) -> list[dict]:
        """Managed positions with ledger settled/T1 split (T+1) and FIFO lots."""
        out = []
        for p in self.db.q("SELECT * FROM positions WHERE status != 'CLOSED'"):
            lots = [dict(r) for r in self.db.q("SELECT buy_date, qty, price FROM lots WHERE isin=? AND qty>0 "
                                               "ORDER BY buy_date, id", p["isin"])]
            settled = t1 = 0
            for lot in lots:
                bd = date.fromisoformat(lot["buy_date"])
                if bd < today and cal.trading_days_between(bd, today) >= 2:
                    settled += lot["qty"]
                elif bd < today:
                    t1 += lot["qty"]
                else:
                    t1 += lot["qty"]                    # bought today: not sellable either
            if settled + t1 == 0:
                continue
            out.append({**dict(p), "qty_settled": settled, "qty_t1": t1, "lots": lots})
        return out

    def update_stop_counters(self, closes: dict[str, float]) -> list[str]:
        """R8 at CLOSE: count consecutive closes <= hard_stop x first entry price."""
        hit = []
        hs = self.p["exit"]["hard_stop"]
        for p in self.db.q("SELECT isin, symbol, first_entry_price, stop_breach_count FROM positions WHERE status!='CLOSED'"):
            c = closes.get(p["isin"])
            if c is None or not p["first_entry_price"]:
                continue
            n = p["stop_breach_count"] + 1 if c <= hs * p["first_entry_price"] else 0
            self.db.x("UPDATE positions SET stop_breach_count=? WHERE isin=?", n, p["isin"])
            if n:
                hit.append(f"{p['symbol']} close {c} <= {hs} x {p['first_entry_price']} ({n} consecutive)")
        return hit

    def record_corporate_actions(self, ref, trade_date: date, run_id: str) -> dict:
        """Dividend register (Step 2b) and CA events for held ISINs with ex-date == trade_date."""
        from ..corporate_actions import dividend_per_share, entitlement_multiplier
        out = {"dividends": 0.0, "events": []}
        if ref is None:
            return out
        held = {p["symbol"]: p for p in self.db.q("SELECT * FROM positions WHERE status != 'CLOSED'")}
        for ca in ref.corporate_actions:
            p = held.get(ca.get("symbol"))
            if not p or ca.get("ex_date") != trade_date.isoformat():
                continue
            qty = self._held(p["isin"])
            subj = ca.get("subject") or ""
            if ca.get("kind") == "DIVIDEND":
                dps = dividend_per_share(subj)
                if dps is None:
                    self.alerts.incident("WARN", "DIVIDEND_UNPARSED", f"{p['symbol']}: '{subj}' - enter it manually",
                                         isin=p["isin"], run_id=run_id)
                    continue
                cur = self.db.x("INSERT OR IGNORE INTO dividends VALUES(?,?,?,?,?,?,?,?)", p["isin"], ca["ex_date"],
                                p["symbol"], dps, qty, round(dps * qty, 2), subj, iso(self.clock.now()))
                if cur.rowcount:
                    out["dividends"] += round(dps * qty, 2)
                    out["events"].append(f"dividend {p['symbol']} {dps}/share x {qty}")
            elif ca.get("kind") in ("SPLIT", "BONUS"):
                mult = entitlement_multiplier(subj)
                self.db.x("INSERT OR IGNORE INTO ca_events VALUES(?,?,?,?,?,?,?)", p["isin"], ca["ex_date"], p["symbol"],
                          ca["kind"], mult, subj, iso(self.clock.now()))
                self.db.x("UPDATE positions SET status='FROZEN_CA' WHERE isin=?", p["isin"])
                out["events"].append(f"{ca['kind']} {p['symbol']} x{mult} (FROZEN_CA until the shares are credited)")
                self.alerts.incident("WARN", "CA_EX_DATE", f"{p['symbol']}: {subj} - FROZEN_CA; valued at expected "
                                     "entitlement; confirm with confirm-position once credited", isin=p["isin"],
                                     run_id=run_id)
        return out

    def ca_adjusted_closes(self, closes: dict[str, float]) -> dict[str, float]:
        """FROZEN_CA after a split/bonus: value at the expected entitlement (price x multiplier) until credited."""
        adj = dict(closes)
        for e in self.db.q("SELECT c.isin, c.multiplier FROM ca_events c JOIN positions p ON p.isin=c.isin "
                           "WHERE p.status='FROZEN_CA' AND c.multiplier IS NOT NULL"):
            if e["isin"] in adj:
                adj[e["isin"]] = adj[e["isin"]] * e["multiplier"]
        return adj

    # ---------------------------------------------------------- valuation --
    def positions_value(self, closes: dict[str, float]) -> tuple[float, list]:
        """closes: isin -> official close. Missing close -> valued at avg cost and flagged."""
        total, rows = 0.0, []
        for p in self.db.q("SELECT * FROM positions WHERE status != 'CLOSED'"):
            q = self._held(p["isin"])
            if q == 0:
                continue
            px = closes.get(p["isin"])
            v = q * (px if px else p["avg_cost"])
            total += v
            rows.append({"isin": p["isin"], "symbol": p["symbol"], "qty": q, "close": px, "value": v,
                         "avg_cost": p["avg_cost"], "status": p["status"], "priced": px is not None})
        return total, rows

    # ----------------------------------------------------------------- close --
    def close_day(self, st: dict, closes: dict[str, float], broker_cash: float, fills: dict, trade_date: date,
                  run_id: str, dividends: float = 0.0) -> dict:
        """Returns the new MACHINE STATE (caller writes it). st = previous state.
        Dividends are paid to the bank, not the trading account: they are added to NAV as a
        cumulative 'distributed' amount so the ex-date price drop is not a loss (Step 2b)."""
        cash = st["strategy_cash"] + fills.get("cash_delta", 0.0)
        units = st["units_outstanding"]
        distributed = float(st["totals"].get("dividends_received", 0.0)) + dividends
        pos_value, rows = self.positions_value(closes)
        pos_value += distributed
        tv_before = pos_value + cash
        nav = tv_before / units if units > 0 else st["nav_per_unit_eod"]
        applied = []
        for f in self.db.q("SELECT * FROM capital_flows WHERE status='PENDING' ORDER BY id"):
            amt = float(f["amount"])
            if f["kind"] == "DEPOSIT":
                if broker_cash < cash + amt - 0.01:
                    self.alerts.incident("WARN", "DEPOSIT_PENDING", f"deposit #{f['id']} ₹{amt:,.2f} not applied: broker "
                                         f"cash {broker_cash:,.2f} < strategy cash {cash:,.2f} + deposit", run_id=run_id)
                    continue
                du = amt / nav
                cash += amt
                units += du
            elif f["kind"] == "WITHDRAWAL":
                if cash < amt:
                    self.alerts.incident("WARN", "WITHDRAWAL_PENDING", f"withdrawal #{f['id']} ₹{amt:,.2f} not applied: "
                                         f"strategy cash {cash:,.2f} < amount (shares are never sold to fund it)",
                                         run_id=run_id)
                    continue
                du = -amt / nav
                cash -= amt
                units += du
            else:
                continue
            self.db.x("UPDATE capital_flows SET status='APPLIED', applied_date=?, nav_per_unit=?, units=? WHERE id=?",
                      trade_date.isoformat(), nav, du, f["id"])
            st["totals"]["net_capital_in"] += amt if f["kind"] == "DEPOSIT" else -amt
            applied.append({"id": f["id"], "kind": f["kind"], "amount": amt, "units": du, "nav": nav})
        tv = pos_value + cash
        nav = tv / units if units > 0 else st["nav_per_unit_eod"]
        peak = st.get("peak_nav_per_unit")
        peak_init = False
        if units > 0 and peak is None:
            peak, peak_init = nav, True                            # Step 1c
        if units > 0 and nav > peak:
            peak = nav
        dd = (1 - nav / peak) if units > 0 and peak else 0.0
        new = dict(st)
        new["totals"] = dict(st["totals"])
        new["totals"]["charges_paid"] += fills.get("charges", 0.0)
        new["totals"]["dividends_received"] = distributed
        new["totals"]["realized_pnl"] = new["totals"].get("realized_pnl", 0.0) + fills.get("realized", 0.0)
        # P01/P02: N changes only at CLOSE and is never reduced below the number of held positions
        from .engine import slots_for
        held_n = len([r for r in rows if r["qty"] > 0])
        n = max(slots_for(tv, self.p), min(held_n, st.get("slots_n") or 0)) if tv > 0 else st.get("slots_n", 5)
        new.update(slots_n=n, slot_target=round(tv / n, 2) if n else 0.0)
        new.update(strategy_cash=round(cash, 2), units_outstanding=units, total_value_eod=round(tv, 2),
                   nav_per_unit_eod=nav, peak_nav_per_unit=peak, drawdown_pct=dd, last_close_date=trade_date.isoformat(),
                   peak_date=trade_date.isoformat() if peak_init or (peak == nav and units > 0) else st.get("peak_date"),
                   consecutive_missed_days=0)
        self.db.x("INSERT OR REPLACE INTO nav_history VALUES(?,?,?,?,?,?,?,?)", trade_date.isoformat(), tv, cash, units,
                  nav, peak, dd, None)
        return {"state": new, "applied_flows": applied, "positions": rows, "peak_initialised": peak_init,
                "unpriced": [r["symbol"] for r in rows if not r["priced"]]}


class BookkeepingError(Exception):
    pass
