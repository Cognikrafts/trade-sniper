"""Turns raw fills into round-trip journal trades.

Rules
- Fills are grouped per (exchange, tradingsymbol) and processed in time order.
- A trade OPENS when the position leaves zero and CLOSES when it returns to zero.
  Adds and partial exits stay inside the same trade.
- A fill that flips the position (e.g. long 50 -> short 25) closes the trade and
  opens a new one with the remainder.
- Equity (NSE/BSE) sells from a flat position that are not MIS are sales of
  holdings bought before your imported history -> status UNMATCHED.
  F&O / MIS sells from flat are normal shorts.
- P&L uses average cost inside a trade; flat-to-flat this equals FIFO.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

SEGMENTS = {"NSE": "EQUITY", "BSE": "EQUITY", "NFO": "FNO", "BFO": "FNO",
            "MCX": "COMMODITY", "CDS": "CURRENCY", "BCD": "CURRENCY"}


def segment_of(exchange: str) -> str:
    return SEGMENTS.get((exchange or "").upper(), "OTHER")


@dataclass
class FillIn:
    uid: str
    trade_id: str
    exchange: str
    tradingsymbol: str
    product: str | None
    transaction_type: str
    quantity: float
    price: float
    fill_time: datetime
    account: str = "live"


@dataclass
class RoundTrip:
    key: str
    tradingsymbol: str
    exchange: str
    product: str | None
    direction: str
    status: str = "OPEN"
    entry_time: datetime | None = None
    exit_time: datetime | None = None
    qty: float = 0.0            # peak position
    open_qty: float = 0.0
    entry_qty: float = 0.0
    entry_value: float = 0.0
    exit_qty: float = 0.0
    exit_value: float = 0.0
    avg_cost: float = 0.0       # running average cost of open qty
    realised: float = 0.0
    fill_uids: list[str] = field(default_factory=list)
    account: str = "live"

    @property
    def sign(self) -> int:
        return 1 if self.direction == "LONG" else -1

    def add_entry(self, f: FillIn, q: float):
        self.avg_cost = (self.avg_cost * self.open_qty + f.price * q) / (self.open_qty + q)
        self.open_qty += q
        self.qty = max(self.qty, self.open_qty)
        self.entry_qty += q
        self.entry_value += f.price * q
        self.entry_time = self.entry_time or f.fill_time
        self._track(f)

    def add_exit(self, f: FillIn, q: float):
        self.realised += self.sign * (f.price - self.avg_cost) * q
        self.open_qty -= q
        self.exit_qty += q
        self.exit_value += f.price * q
        self.exit_time = f.fill_time
        if abs(self.open_qty) < 1e-9:
            self.open_qty = 0
            self.status = "CLOSED"
        self._track(f)

    def _track(self, f: FillIn):
        if f.uid not in self.fill_uids:
            self.fill_uids.append(f.uid)
        if not self.product and f.product:
            self.product = f.product

    def as_row(self) -> dict:
        return dict(
            key=self.key, tradingsymbol=self.tradingsymbol, exchange=self.exchange,
            segment=segment_of(self.exchange), product=self.product,
            direction=self.direction, status=self.status,
            entry_time=self.entry_time, exit_time=self.exit_time,
            qty=self.qty, open_qty=self.open_qty,
            avg_entry=round(self.entry_value / self.entry_qty, 4) if self.entry_qty else None,
            avg_exit=round(self.exit_value / self.exit_qty, 4) if self.exit_qty else None,
            gross_pnl=round(self.realised, 2) if self.status != "UNMATCHED" else None,
            fill_uids=self.fill_uids, account=self.account,
        )


def build_round_trips(fills: list[FillIn]) -> list[RoundTrip]:
    groups: dict[tuple, list[FillIn]] = defaultdict(list)
    for f in fills:
        groups[(f.account, f.exchange, f.tradingsymbol)].append(f)  # paper and live never mix

    out: list[RoundTrip] = []
    for (acct, exch, sym), fl in groups.items():
        pre = "P:" if acct == "paper" else ""
        fl.sort(key=lambda f: (f.fill_time, f.trade_id))
        pos = 0.0
        cur: RoundTrip | None = None
        is_equity = segment_of(exch) == "EQUITY"

        for f in fl:
            side = 1 if f.transaction_type.upper() == "BUY" else -1
            left = float(f.quantity)
            while left > 1e-9:
                if abs(pos) < 1e-9:
                    if side == -1 and is_equity and (f.product or "").upper() != "MIS":
                        # Selling shares bought before the history we have.
                        u = RoundTrip(key=f"{pre}U:{f.uid}", tradingsymbol=sym, exchange=exch, account=acct,
                                      product=f.product, direction="LONG", status="UNMATCHED",
                                      exit_time=f.fill_time, qty=left, exit_qty=left,
                                      exit_value=f.price * left, fill_uids=[f.uid])
                        out.append(u)
                        left = 0
                        break
                    cur = RoundTrip(key=f"{pre}{exch}:{sym}:{f.uid}", tradingsymbol=sym, exchange=exch, account=acct,
                                    product=f.product, direction="LONG" if side > 0 else "SHORT")
                    cur.add_entry(f, left)
                    pos = side * left
                    left = 0
                elif side * pos > 0:                     # adding
                    cur.add_entry(f, left)
                    pos += side * left
                    left = 0
                else:                                    # reducing / closing
                    q = min(left, abs(pos))
                    cur.add_exit(f, q)
                    pos += side * q
                    left -= q
                    if abs(pos) < 1e-9:
                        pos = 0
                        out.append(cur)
                        cur = None
        if cur:
            out.append(cur)
    return out
