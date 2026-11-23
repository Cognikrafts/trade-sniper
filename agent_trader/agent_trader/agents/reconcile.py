"""A5 Reconciliation - Rulebook Step 1d-1j (read-only broker).

Broker holdings (OpenAlgo /holdings) carry symbol + quantity only, keyed here to ISIN through the
managed positions (and the nse_data instrument master for unknown holdings).

Expected broker holding quantity = ledger lots bought BEFORE today + quantity sold today
(intraday buys/sells appear in the position book, not in holdings, until the next day).
OpenAlgo does not split settled vs T1 in /holdings: a broker quantity equal to either the
settled-only or the settled+T1 ledger quantity is accepted, and which one matched is recorded.
VERIFY this during paper trading (Zerodha holdings: `quantity` vs `t1_quantity`).

Outcomes per managed ISIN: OK | FROZEN_CA (a split/bonus/merger with a recent ex-date explains
the gap; owner confirms) | FROZEN_UNEXPLAINED (no explanation; broker quantity recorded as fact,
no orders, owner asked). A frozen position that matches again returns to ACTIVE only for
FROZEN_CA; FROZEN_UNEXPLAINED needs `agent_trader confirm-position`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from ..broker.base import BrokerError
from ..clock import iso

CA_EXPLAINS = {"SPLIT", "BONUS", "MERGER", "DEMERGER", "RIGHTS"}


@dataclass
class ReconResult:
    ok: bool = True                       # broker data fetched and nothing blocks buys
    positions: list = field(default_factory=list)
    unknown_holdings: list = field(default_factory=list)
    cash: dict = field(default_factory=dict)
    continuity_ok: bool = True
    reconcile_only: bool = False
    missed_days: int = 0
    issues: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"ok": self.ok, "positions": self.positions, "unknown_holdings": self.unknown_holdings,
                "cash": self.cash, "continuity_ok": self.continuity_ok, "reconcile_only": self.reconcile_only,
                "missed_days": self.missed_days, "issues": self.issues}


def ledger_quantities(db, cal, isin: str, today: date) -> dict:
    """settled (bought >= 2 sessions ago, T+1), t1 (bought on the previous session), today."""
    out = {"settled": 0, "t1": 0, "today": 0}
    for lot in db.q("SELECT buy_date, qty FROM lots WHERE isin=? AND qty>0", isin):
        bd = date.fromisoformat(lot["buy_date"])
        if bd >= today:
            out["today"] += lot["qty"]
        elif cal.trading_days_between(bd, today) >= 2:
            out["settled"] += lot["qty"]
        else:
            out["t1"] += lot["qty"]
    return out


def sold_today(db, isin: str, today: date) -> int:
    r = db.one("SELECT COALESCE(SUM(qty),0) q FROM fills WHERE isin=? AND side='SELL' AND trade_date=? AND booked=1",
               isin, today.isoformat())
    return int(r["q"])


class Reconciler:
    def __init__(self, db, broker, params, cal, alerts, clock):
        self.db, self.b, self.p, self.cal, self.alerts, self.clock = db, broker, params, cal, alerts, clock

    def continuity(self, today: date, last_close: str | None) -> tuple[bool, int]:
        """G6: (previous trading day has a CLOSE, consecutive trading days missed)."""
        if last_close is None:
            return True, 0                                     # first run ever
        missed = self.cal.trading_days_between(date.fromisoformat(last_close), self.cal.prev_trading_day(today))
        return missed == 0, max(missed, 0)

    def run(self, today: date, ref, strategy_cash: float, last_close: str | None, run_id: str) -> ReconResult:
        res = ReconResult()
        res.continuity_ok, res.missed_days = self.continuity(today, last_close)
        if not res.continuity_ok:
            res.reconcile_only = True
            res.issues.append(f"G6: {res.missed_days} trading day(s) without a CLOSE run -> reconcile-only")
            self.alerts.incident("WARN", "CONTINUITY", res.issues[-1], run_id=run_id)
        try:
            holdings = self.b.holdings()
            funds = self.b.funds()
        except BrokerError as e:
            res.ok = False
            res.issues.append(f"broker data unavailable: {e}")
            self.alerts.incident("WARN", "RECON_BROKER", res.issues[-1], run_id=run_id)
            return res
        by_symbol = {}
        for h in holdings:
            if (h.get("exchange") in (None, "NSE", "BSE")) and h["quantity"]:
                by_symbol[h["symbol"]] = by_symbol.get(h["symbol"], 0) + h["quantity"]
        managed = {r["isin"]: dict(r) for r in self.db.q("SELECT * FROM positions")}
        managed_symbols = {p["symbol"]: isin for isin, p in managed.items()}
        excluded = set(self.p.get("manual_holdings_excluded") or [])

        for isin, pos in sorted(managed.items()):
            lq = ledger_quantities(self.db, self.cal, isin, today)
            expected_full = lq["settled"] + lq["t1"] + sold_today(self.db, isin, today)
            expected_settled = lq["settled"] + sold_today(self.db, isin, today)
            broker_qty = by_symbol.get(pos["symbol"], 0)
            if expected_full == 0 and broker_qty == 0 and lq["today"] == 0:
                continue                                     # closed position
            row = {"isin": isin, "symbol": pos["symbol"], "ledger_settled": lq["settled"], "ledger_t1": lq["t1"],
                   "ledger_today": lq["today"], "broker_qty": broker_qty, "expected_qty": expected_full,
                   "matched_as": None, "status": pos["status"]}
            if broker_qty == expected_full:
                row["matched_as"] = "settled+t1"
            elif lq["t1"] and broker_qty == expected_settled:
                row["matched_as"] = "settled_only"
            if row["matched_as"]:
                if pos["status"] == "FROZEN_CA":
                    self._set_status(isin, "ACTIVE")
                    row["status"] = "ACTIVE"
                    self.alerts.incident("INFO", "UNFROZEN", f"{pos['symbol']}: quantity matches again ({broker_qty})",
                                         isin=isin, run_id=run_id, send=True)
            else:
                ca = self._recent_ca(ref, pos["symbol"], today)
                new = "FROZEN_CA" if ca else "FROZEN_UNEXPLAINED"
                if pos["status"] != new and pos["status"] != "FROZEN_UNEXPLAINED":
                    self._set_status(isin, new)
                row["status"] = new if pos["status"] != "FROZEN_UNEXPLAINED" else "FROZEN_UNEXPLAINED"
                why = (f"corporate action {ca['kind']} ex {ca['ex_date']} ({ca.get('subject', '')}) - confirm the "
                       "new quantity/ISIN" if ca else "no corporate action explains it - owner must confirm "
                       "(agent_trader confirm-position)")
                self.alerts.incident("CRITICAL" if not ca else "WARN", row["status"],
                                     f"{pos['symbol']}: broker {broker_qty} vs ledger {expected_full}: {why}",
                                     isin=isin, run_id=run_id)
            res.positions.append(row)

        for sym, qty in sorted(by_symbol.items()):
            if sym in managed_symbols:
                continue
            isin = ref.by_symbol.get(sym) if ref else None
            if isin and isin in excluded:
                continue
            res.unknown_holdings.append({"symbol": sym, "isin": isin, "qty": qty})
            self.alerts.incident("WARN", "UNKNOWN_HOLDING", f"{sym} x{qty} is not managed by the strategy - never "
                                 "traded; only the owner can classify it", isin=isin, run_id=run_id)

        avail = funds["available_cash"]
        tol = self.p["cash"]["tolerance_inr"]
        cash_ok = avail >= strategy_cash - tol
        res.cash = {"broker_available": avail, "strategy_cash": strategy_cash, "ok": cash_ok}
        if not cash_ok:
            res.issues.append(f"1h: broker cash {avail:,.2f} < strategy cash {strategy_cash:,.2f} - {tol}: no buys")
            self.alerts.incident("WARN", "CASH_SHORT", "Strategy cash used outside the strategy: " + res.issues[-1],
                                 run_id=run_id)
        res.ok = cash_ok and not res.unknown_holdings
        return res

    def _recent_ca(self, ref, symbol: str, today: date):
        if not ref:
            return None
        lo = (today - timedelta(days=15)).isoformat()
        for ca in ref.corporate_actions:
            if ca.get("symbol") == symbol and ca.get("kind") in CA_EXPLAINS and ca.get("ex_date") \
                    and lo <= ca["ex_date"] <= today.isoformat():
                return ca
        return None

    def _set_status(self, isin: str, status: str):
        self.db.x("UPDATE positions SET status=?, updated_at=? WHERE isin=?", status, iso(self.clock.now()), isin)
