"""Broker interface + least-privilege wrapper.

Every agent except execution receives a ReadOnlyBroker: calling an order method raises
PermissionError. Only agents/execution.py is given the order-capable object (A8).

Result types are plain dicts with normalised keys (see each method). Quantities are ints.
"""
from __future__ import annotations

from dataclasses import dataclass


class BrokerError(Exception):
    """Broker/transport failure. `kind` lets callers react without parsing text."""

    def __init__(self, message: str, kind: str = "error", http_status: int | None = None, verbatim: str = ""):
        super().__init__(message)
        self.kind = kind                    # error | auth | rate_limit | maybe_placed | rejected | semi_auto | not_found
        self.http_status = http_status
        self.verbatim = verbatim or message


@dataclass
class PlaceResult:
    ok: bool
    order_id: str | None
    status: str                 # PLACED | REJECTED | UNKNOWN (maybe placed: reconcile before anything else)
    message: str                # broker message, verbatim (G12)
    mode: str | None = None     # "analyze" in OpenAlgo analyzer (paper) mode


class BrokerBase:
    # ---- read ----
    def session_ok(self) -> tuple[bool, str]: ...                     # Step 0d
    def analyzer_mode(self) -> bool | None: ...                       # True = paper/sandbox
    def funds(self) -> dict: ...                                      # {available_cash}
    def holdings(self) -> list[dict]: ...                             # [{symbol, quantity, product}]
    def orderbook(self) -> list[dict]: ...                            # [{order_id, symbol, side, qty, price, status}]
    def tradebook(self) -> list[dict]: ...                            # [{order_id, symbol, side, qty, price, ts}]
    def order_status(self, order_id: str) -> dict: ...
    def quotes(self, symbols: list[str], exchange: str = "NSE") -> dict[str, dict]: ...   # symbol -> quote
    def history_daily(self, symbol: str, start: str, end: str, exchange: str = "NSE") -> list[dict]: ...
    def instrument(self, symbol: str, exchange: str = "NSE") -> dict: ...                  # {tick_size, lotsize}
    # ---- order (A8 only) ----
    def place_limit_order(self, symbol: str, side: str, qty: int, price: float, tag: str) -> PlaceResult: ...
    def cancel_order(self, order_id: str, tag: str) -> tuple[bool, str]: ...


READ_METHODS = frozenset({"session_ok", "analyzer_mode", "funds", "holdings", "orderbook", "tradebook",
                          "order_status", "quotes", "history_daily", "instrument"})


class ReadOnlyBroker:
    """Exposes only READ_METHODS of the wrapped broker."""

    def __init__(self, inner: BrokerBase):
        object.__setattr__(self, "_inner", inner)

    def __getattr__(self, name):
        if name in READ_METHODS:
            return getattr(self._inner, name)
        raise PermissionError(f"broker.{name} is not allowed through the read-only broker (only execution may)")

    def __setattr__(self, name, value):
        raise PermissionError("read-only broker is immutable")
