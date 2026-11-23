"""A7 risk gatekeeper (independent recompute) and A8 execution (intent-first, interlock, G10-G12, KILL)."""
import copy

import pytest

from agent_trader.agents import risk
from agent_trader.agents.engine import evaluate
from agent_trader.agents.execution import Execution
from agent_trader.broker.base import BrokerError, PlaceResult
from agent_trader.broker.sim import SimBroker
from tests.scenario import TODAY, base, position

A, H = "INE000A01011", "INE000H01011"


def review(params, inp, proposals, **over):
    kw = dict(params=params, run=inp.run, strategy_state=inp.strategy_state, state=inp.state,
              positions={p["isin"]: p for p in inp.positions}, market=inp.market, reference=inp.reference,
              broker_cash=inp.broker_cash, orders_today=inp.orders_today, ticks=inp.ticks,
              reconcile_only=inp.reconcile_only)
    kw.update(over)
    return risk.review(proposals, **kw)


def test_risk_approves_engine_output(params):
    inp = base(params, run="EXECUTE")
    out = evaluate(inp)
    [d] = review(params, inp, out["proposals"])
    assert d["decision"] == "APPROVE"


@pytest.mark.parametrize("mutate,code", [
    (lambda p: p.update(qty=p["qty"] * 3, value=round(p["qty"] * 3 * p["limit_price"], 2)), "G1"),
    (lambda p: p.update(limit_price=round(p["limit_price"] * 1.05, 2), value=round(p["qty"] * p["limit_price"] * 1.05, 2)),
     "G9"),
    (lambda p: p.update(limit_price=70.33, value=round(p["qty"] * 70.33, 2)), "G9"),            # off tick
    (lambda p: p.update(value=p["value"] + 100), "VALUE"),
    (lambda p: p.update(symbol="ZZZ"), "G8"),
    (lambda p: p.update(qty=2.5), "G8"),
    (lambda p: p.update(rule="R2"), "RULE"),
])
def test_risk_drops_mismatches(params, mutate, code):
    inp = base(params, run="EXECUTE")
    p = copy.deepcopy(evaluate(inp)["proposals"][0])
    mutate(p)
    [d] = review(params, inp, [p])
    assert d["decision"] == "DROP" and code in d["reason"], d


def test_risk_state_cash_and_settled(params):
    inp = base(params, run="EXECUTE")
    p = evaluate(inp)["proposals"][0]
    assert review(params, inp, [p], strategy_state="CAUTION")[0]["decision"] == "DROP"
    assert review(params, inp, [p], reconcile_only=True)[0]["decision"] == "DROP"
    assert "G4" in review(params, inp, [p], broker_cash=1000)[0]["reason"]
    sell = {"id": "SELL-x", "isin": H, "symbol": "HOLD", "side": "SELL", "qty": 50, "limit_price": 69.65,
            "value": round(50 * 69.65, 2), "rule": "R2"}
    inp2 = base(params, run="EXECUTE", positions=[position(H, "HOLD", qty_settled=10)])
    assert "SETTLED" in review(params, inp2, [sell])[0]["reason"]                   # no BTST
    inp3 = base(params, run="EXECUTE", positions=[position(H, "HOLD")])
    assert review(params, inp3, [sell])[0]["decision"] == "APPROVE"


def test_risk_cumulative_caps(params):
    inp = base(params, run="EXECUTE")
    p = evaluate(inp)["proposals"][0]
    dup = dict(p, id="dup")
    res = review(params, inp, [p, dup])
    assert [r["decision"] for r in res] == ["APPROVE", "DROP"] and "same ISIN" in res[1]["reason"]


# ------------------------------------------------------------------ execution --
def mk(db, alerts, clock, params, sim=None, mode="PAPER", enabled=True):
    sim = sim or SimBroker(cash=1e6, analyzer=True)
    sleeps = []
    return Execution(db, sim, params, alerts, clock, mode, sleep=sleeps.append, orders_enabled=enabled), sim, sleeps


def order(i=0, isin=A, sym="AAA", side="BUY", qty=10, px=70.35, rule="R1"):
    return {"id": f"{side}-{isin}", "isin": isin, "symbol": sym, "side": side, "qty": qty, "limit_price": px,
            "value": round(qty * px, 2), "rule": rule, "sector": "BANK", "theme": "CREDIT", "ref_high_52w": 100.0}


def test_execution_places_with_intent_spacing_and_tag(db, alerts, clock, params):
    exe, sim, sleeps = mk(db, alerts, clock, params)
    res = exe.place([order(), order(isin="INE000B01011", sym="BBB")], "EXECUTE-2026-11-23", TODAY)
    assert [r["status"] for r in res] == ["PLACED", "PLACED"]
    assert sleeps == [1.0]                                                  # G11 spacing between orders
    assert all(o["tag"] == "DIPREC_IN_v1" for o in sim.orders)
    rows = db.q("SELECT intent_id, status, broker_order_id FROM orders ORDER BY intent_id")
    assert [r["status"] for r in rows] == ["PLACED", "PLACED"] and all(r["broker_order_id"] for r in rows)
    again = exe.place([order()], "EXECUTE-2026-11-23", TODAY)              # restart: no duplicate
    assert again[0]["status"] == "DUPLICATE" and len(sim.orders) == 2


@pytest.mark.parametrize("analyzer,mode,ok", [(True, "PAPER", True), (False, "PAPER", False),
                                              (False, "LIVE", True), (True, "LIVE", False)])
def test_paper_live_interlock(db, alerts, clock, params, analyzer, mode, ok):
    exe, sim, _ = mk(db, alerts, clock, params, SimBroker(cash=1e6, analyzer=analyzer), mode=mode)
    assert exe.interlock()[0] is ok
    res = exe.place([order()], "E", TODAY)
    assert (res[0]["status"] == "PLACED") is ok and (len(sim.orders) == 1) is ok


def test_disabled_and_no_session(db, alerts, clock, params):
    exe, sim, _ = mk(db, alerts, clock, params, enabled=False)
    assert exe.place([order()], "E", TODAY)[0]["status"] == "NOT_SENT" and not sim.orders
    exe, sim, _ = mk(db, alerts, clock, params)
    sim.session = False                                                    # T3
    assert exe.place([order()], "E", TODAY)[0]["status"] == "NOT_SENT"


def test_rejections_verbatim_no_retry_and_limit(db, alerts, clock, params):    # T10 / G12
    exe, sim, _ = mk(db, alerts, clock, params)
    sim.reject_next = ["RMS:Margin Exceeds", "Order price is out of the circuit", "RMS:Margin Exceeds", "x"]
    res = exe.place([order(isin=f"INE000{c}01011", sym=c * 3) for c in "ABCD"], "E", TODAY)
    assert [r["status"] for r in res] == ["REJECTED"] * 3                   # stops after 3
    assert db.one("SELECT broker_message FROM orders WHERE isin='INE000A01011'")["broker_message"] == "RMS:Margin Exceeds"
    assert db.one("SELECT 1 FROM incidents WHERE code='REJECT_LIMIT'")
    assert sim.calls.count("place_limit_order") == 3


def test_ddpi_rejection_is_critical(db, alerts, clock, params):                # T11
    exe, sim, _ = mk(db, alerts, clock, params)
    sim.reject_next = ["Sell authorisation required: DDPI/eDIS not active"]
    exe.place([order(side="SELL", rule="R2")], "E", TODAY)
    assert db.one("SELECT level FROM incidents WHERE code='ORDER_REJECTED'")["level"] == "CRITICAL"


def test_route_failure_stops_run(db, alerts, clock, params):                   # T4 (HTTP 403 / IP)
    exe, sim, _ = mk(db, alerts, clock, params)
    sim.fail["place_limit_order"] = BrokerError("placeorder: HTTP 403 IP not whitelisted", kind="auth")
    res = exe.place([order(), order(isin="INE000B01011", sym="BBB")], "E", TODAY)
    assert len(res) == 1 and res[0]["status"] == "NOT_SENT"
    assert db.one("SELECT level FROM incidents WHERE code='ORDER_ROUTE'")["level"] == "CRITICAL"


def test_unknown_outcome_resolved_from_orderbook(db, alerts, clock, params):
    exe, sim, _ = mk(db, alerts, clock, params)
    real = sim.place_limit_order

    def lost(*a, **k):                    # the order reaches the broker but the reply is lost (HTTP 502)
        real(*a, **k)
        return PlaceResult(False, None, "UNKNOWN", "broker reply lost; order may have been placed")

    sim.place_limit_order = lost
    res = exe.place([order()], "E", TODAY)
    assert res[0]["status"] == "UNKNOWN" and db.one("SELECT 1 FROM incidents WHERE code='ORDER_UNKNOWN'")
    assert exe.resolve_unknown(TODAY) == 1
    r = db.one("SELECT status, broker_order_id FROM orders")
    assert r["broker_order_id"] == "SIM000001" and r["status"] == "OPEN"


def test_kill_cancels_open_orders(db, alerts, clock, params):
    exe, sim, _ = mk(db, alerts, clock, params)
    exe.place([order(), order(isin="INE000B01011", sym="BBB")], "E", TODAY)
    out = exe.cancel_all_open(TODAY, "MONITOR")
    assert [o["cancelled"] for o in out] == [True, True]
    assert {o["status"] for o in sim.orders} == {"CANCELLED"}
