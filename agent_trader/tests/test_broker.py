"""Broker layer: read-only wrapper, OpenAlgo adapter against documented response shapes."""
import pytest

from agent_trader.broker import READ_METHODS, BrokerError, ReadOnlyBroker
from agent_trader.broker.openalgo import OpenAlgoBroker
from agent_trader.broker.sim import SimBroker


class Transport:
    """Records requests; replies from a {path: (status, payload)} table (or a callable)."""

    def __init__(self, replies):
        self.replies, self.calls = replies, []

    def __call__(self, path, body):
        self.calls.append((path, body))
        r = self.replies[path]
        return r(body) if callable(r) else r


def oa(replies):
    t = Transport(replies)
    return OpenAlgoBroker("http://127.0.0.1:5000", "KEY", transport=t), t


def test_read_only_wrapper_blocks_orders():
    ro = ReadOnlyBroker(SimBroker(cash=100))
    assert ro.funds() == {"available_cash": 100}
    for name in ("place_limit_order", "cancel_order"):
        with pytest.raises(PermissionError):
            getattr(ro, name)
    with pytest.raises(PermissionError):
        ro._inner_swap = 1
    assert "place_limit_order" not in READ_METHODS and "cancel_order" not in READ_METHODS


def test_empty_api_key_fails_every_call_as_auth():
    b = OpenAlgoBroker("http://x", "", transport=lambda p, body: pytest.fail("must not be called"))
    assert b.session_ok()[0] is False
    with pytest.raises(BrokerError) as e:
        b.place_limit_order("A", "BUY", 1, 10, "T")
    assert e.value.kind == "auth"


def test_placeorder_exact_fields_and_top_level_orderid():
    b, t = oa({"placeorder": (200, {"status": "success", "orderid": "250408001003813", "mode": "analyze"})})
    r = b.place_limit_order("YESBANK", "BUY", 3, 16.05, "DIPREC_IN_v1")
    assert (r.ok, r.order_id, r.status, r.mode) == (True, "250408001003813", "PLACED", "analyze")
    path, body = t.calls[0]
    assert path == "placeorder"
    assert body == {"apikey": "KEY", "strategy": "DIPREC_IN_v1", "symbol": "YESBANK", "action": "BUY",
                    "exchange": "NSE", "pricetype": "LIMIT", "product": "CNC", "quantity": "3", "price": "16.05",
                    "trigger_price": "0", "disclosed_quantity": "0"}       # exactly the 11 OrderSchema fields


@pytest.mark.parametrize("reply,status", [
    ((502, {"status": "error", "message": "broker reply lost; order may have been placed"}), "UNKNOWN"),
    ((429, {"status": "error", "message": "rate limit"}), "NOT_SENT"),
    ((400, {"status": "error", "message": "RMS: insufficient funds"}), "REJECTED"),
    ((200, {"status": "error", "message": "Order rejected: circuit limit"}), "REJECTED"),
    ((200, {"status": "success"}), "UNKNOWN"),                                   # success without orderid
])
def test_placeorder_outcomes(reply, status):
    b, _ = oa({"placeorder": reply})
    r = b.place_limit_order("A", "SELL", 1, 10, "T")
    assert not r.ok and r.status == status and r.order_id is None
    if status == "REJECTED":
        assert r.message == reply[1]["message"]                                  # verbatim (G12)


def test_semi_auto_is_not_an_order():
    b, _ = oa({"placeorder": (200, {"status": "success", "mode": "semi_auto", "pending_order_id": 123,
                                    "message": "Order queued for approval in Action Center"})})
    with pytest.raises(BrokerError) as e:
        b.place_limit_order("A", "BUY", 1, 10, "T")
    assert e.value.kind == "semi_auto"


def test_auth_error_raises():
    b, _ = oa({"placeorder": (403, {"status": "error", "message": "Invalid openalgo apikey"})})
    with pytest.raises(BrokerError) as e:
        b.place_limit_order("A", "BUY", 1, 10, "T")
    assert e.value.kind == "auth"


def test_invalid_order_args():
    b, _ = oa({})
    for args in (("A", "BUY", 0, 10), ("A", "HOLD", 1, 10), ("A", "BUY", 1.5, 10), ("A", "BUY", 1, 0)):
        with pytest.raises(ValueError):
            b.place_limit_order(*args, "T")


def test_cancel_requires_strategy():
    b, t = oa({"cancelorder": (200, {"status": "success", "orderid": "1"})})
    assert b.cancel_order("1", "DIPREC_IN_v1") == (True, "success")
    assert t.calls[0][1] == {"apikey": "KEY", "orderid": "1", "strategy": "DIPREC_IN_v1"}


def test_read_shapes():
    b, _ = oa({
        "funds": (200, {"status": "success", "data": {"availablecash": "320.66", "collateral": "0.00"}}),
        "holdings": (200, {"status": "success", "data": {"holdings": [
            {"symbol": "RELIANCE", "exchange": "NSE", "product": "CNC", "quantity": 1, "pnl": -1, "pnlpercent": -1}],
            "statistics": {}}}),
        "orderbook": (200, {"status": "success", "data": {"orders": [
            {"action": "BUY", "symbol": "YESBANK", "exchange": "NSE", "orderid": "9", "product": "CNC",
             "quantity": "2", "price": 16.5, "pricetype": "LIMIT", "order_status": "open", "timestamp": "x"}],
            "statistics": {}}}),
        "tradebook": (200, {"status": "success", "data": [
            {"action": "BUY", "symbol": "YESBANK", "orderid": "9", "quantity": 2.0, "average_price": 16.4,
             "timestamp": "13:58:03", "trade_value": 32.8, "product": "CNC"}]}),
        "analyzer": (200, {"status": "success", "data": {"analyze_mode": True, "mode": "analyze"}}),
        "multiquotes": (200, {"status": "success", "results": [
            {"symbol": "BAD", "exchange": "NSE", "error": "not found"},
            {"symbol": "RELIANCE", "exchange": "NSE", "data": {"open": 1, "high": 2, "low": 0.5, "ltp": 1.5,
                                                               "prev_close": 1.4, "volume": 9}}]}),
        "history": (200, {"status": "success", "data": [
            {"timestamp": 1763577000, "open": 1, "high": 2, "low": 0.5, "close": 1.5, "volume": 100}]}),
        "symbol": (200, {"status": "success", "data": {"tick_size": 0.05, "lotsize": 1, "brsymbol": "RELIANCE-EQ"}}),
    })
    assert b.funds()["available_cash"] == 320.66
    assert b.holdings() == [{"symbol": "RELIANCE", "exchange": "NSE", "product": "CNC", "quantity": 1}]
    o = b.orderbook()[0]
    assert (o["order_id"], o["qty"], o["status"], o["side"]) == ("9", 2, "OPEN", "BUY")
    tr = b.tradebook()[0]
    assert (tr["order_id"], tr["qty"], tr["price"]) == ("9", 2, 16.4)
    assert b.analyzer_mode() is True
    q = b.quotes(["RELIANCE", "BAD"])
    assert set(q) == {"RELIANCE"} and q["RELIANCE"]["ltp"] == 1.5 and q["RELIANCE"]["upper_circuit"] is None
    h = b.history_daily("RELIANCE", "2025-01-01", "2026-11-20")
    assert h == [{"date": "2025-11-20", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 100.0}]
    assert b.instrument("RELIANCE")["tick_size"] == 0.05
    assert b.session_ok() == (True, "")


def test_session_down():
    b, _ = oa({"funds": (403, {"status": "error", "message": "session expired"})})
    ok, why = b.session_ok()
    assert not ok and "403" in why
