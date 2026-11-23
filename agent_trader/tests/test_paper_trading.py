"""End-to-end paper trading through the orchestrator with SimBroker (OpenAlgo analyzer mode):
PLAN proposes -> EXECUTE rebuilds, risk approves, execution places -> fills -> CLOSE books ->
later recovery exit (R2) -> realised P&L. Plus KILL, Step 5a, dividends, T17, Claude guard."""
import os
from datetime import date, timedelta

import pytest

from agent_trader.agents.watchlist import DirSource
from agent_trader.app import build
from agent_trader.broker.sim import SimBroker
from agent_trader.cli import main as cli
from agent_trader.clock import FixedClock
from agent_trader.llm import Claude, checked_summary, numbers
from agent_trader.settings import load_settings
from tests.conftest import MON, ist, snapshot_doc

WL = ("symbol,isin,sector,theme,status,score,pe,pe_basis,pe_5y_median,pe_data_date,next_results_date,last_results_date\n"
      "HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,0.8,10,FWD,12,2026-11-20,2027-01-20,2026-10-20\n")
H = "INE040A01034"


def candles(end: date, n=300, close=70.0, high=100.0):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append({"date": d.isoformat(), "open": close, "high": high if len(out) == 50 else close * 1.01,
                        "low": close * 0.99, "close": close, "volume": 50_000_000})
        d -= timedelta(days=1)
    return list(reversed(out))


def write_ref(refdir, d, close=70.0, **data):
    import json
    doc = snapshot_doc(d, eod=date.fromordinal(d.toordinal() - (3 if d.weekday() == 0 else 1)).isoformat(), **data)
    for r in doc["data"]["bhavcopy"]:
        if r["symbol"] == "HDFCBANK":
            r["close"] = close
    for r in doc["data"]["high_low_52w"]:
        if r["symbol"] == "HDFCBANK":
            r["high_52w"] = 100.0
    doc["data"]["corporate_actions"] = data.get("corporate_actions", [])
    doc["data"]["board_meetings"] = []
    os.makedirs(refdir, exist_ok=True)
    with open(os.path.join(refdir, f"reference_snapshot_{d}.json"), "w") as fh:
        json.dump(doc, fh)


@pytest.fixture
def env(tmp_path):
    hol = tmp_path / "holidays.csv"
    hol.write_text("date,description\n2026-12-25,Christmas\n")
    refdir = str(tmp_path / "refdata")
    for i in range(0, 12):
        d = MON + timedelta(days=i)
        if d.weekday() < 5:
            write_ref(refdir, d)
    s = load_settings({"BROKER": "sim", "DATA_DIR": str(tmp_path / "data"), "HOLIDAYS_FILE": str(hol),
                       "NSE_DATA_REFDATA_DIR": refdir, "WATCHLIST_DIR": str(tmp_path / "bucket"),
                       "ORDERS_ENABLED": "true"})
    clock = FixedClock(ist(2026, 11, 20, 18, 0))
    sim = SimBroker(cash=500000, analyzer=True)
    sim.history["HDFCBANK"] = candles(date(2026, 12, 10))
    sim.quote["HDFCBANK"] = {"ltp": 70.0, "open": 70.0, "prev_close": 70.0}
    sim.quote["NIFTY"] = {"ltp": 24000, "prev_close": 24050}
    sim.quote["INDIAVIX"] = {"ltp": 13.0}
    app = build(s, clock, broker=sim, watch_source=DirSource(str(tmp_path / "bucket")))
    os.makedirs(tmp_path / "bucket" / "inbox", exist_ok=True)
    (tmp_path / "bucket" / "inbox" / "watchlist_2026-11-20.csv").write_text(WL)
    app.intake.poll()
    # day 0: capital in, peak set at a CLOSE, then ACTIVE
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-20','DEPOSIT',500000,'PENDING')")
    app.state.set_control("ACTIVE", "paper trading start")
    return app, sim, clock, refdir


def day(app, clock, d, until="17:00", hook=None):
    sim = app.broker_rw
    if clock.now().date() != d:
        sim.new_day()
    clock.set(ist(d.year, d.month, d.day, 7, 50))
    h, m = (int(x) for x in until.split(":"))
    end = ist(d.year, d.month, d.day, h, m)
    while clock.now() <= end:
        app.orchestrator.tick()
        if hook:
            hook(clock.now())
        clock.advance(minutes=20)


def report(app, run_id):
    r = app.db.one("SELECT body FROM reports WHERE run_id=?", run_id)
    return r["body"] if r else ""


def set_price(sim, px, d, app=None):
    sim.quote["HDFCBANK"] = {"ltp": px, "open": px, "prev_close": px}
    sim.history["HDFCBANK"] = [dict(c, close=px) if c["date"] >= d.isoformat() else c for c in sim.history["HDFCBANK"]]
    if app is not None:
        app.orchestrator.md.invalidate("HDFCBANK")


def test_full_paper_cycle_buy_fill_hold_exit(env):
    app, sim, clock, refdir = env
    # Monday: deposit applied at CLOSE; no orders because the peak is only set at this CLOSE (Step 1c)
    day(app, clock, MON)
    st = app.state.latest()
    assert st["strategy_cash"] == 500000 and st["slots_n"] == 10 and st["slot_target"] == 50000
    # Tuesday: PLAN proposes R1, EXECUTE places it, exchange fills, CLOSE books
    tue = date(2026, 11, 24)

    def fill(now):
        if now.hour == 10 and now.minute < 20:
            sim.match()
    day(app, clock, tue, hook=fill)
    plan = report(app, "PLAN-2026-11-24")
    assert "HEADLINE: 1 order(s) planned." in plan and "PROPOSED BUY HDFCBANK(INE040A01034)" in plan
    ex = report(app, "EXECUTE-2026-11-24")
    assert "HEADLINE: 1 order(s) placed." in ex and "PLACED: BUY HDFCBANK" in ex
    o = app.db.one("SELECT * FROM orders")
    assert (o["status"], o["rule"], o["filled_qty"]) == ("COMPLETE", "R1", o["qty"]) and o["qty"] == 710
    assert sim.orders[0]["tag"] == "DIPREC_IN_v1" and sim.orders[0]["price"] == 70.35
    pos = app.db.one("SELECT * FROM positions")
    assert pos["first_entry_price"] == 70.0 and pos["ref_high_52w_at_entry"] == pytest.approx(100.0)
    st = app.state.latest()
    assert st["strategy_cash"] == pytest.approx(500000 - 710 * 70.0 - o["charges"])
    # Wed..: no more buys (holding, one slot used), position held
    day(app, clock, date(2026, 11, 25))
    assert app.db.one("SELECT COUNT(*) n FROM orders")["n"] == 1
    # recovery: close 99 >= 0.98 x min(52w high 100, ref 100) -> R2 sells all settled shares
    thu = date(2026, 11, 26)
    write_ref(refdir, thu, close=99.0)
    set_price(sim, 99.0, date(2026, 11, 25), app)

    def fill2(now):
        if now.hour == 10 and now.minute < 20:
            sim.match()
    day(app, clock, thu, hook=fill2)
    assert "PROPOSED SELL HDFCBANK" in report(app, "PLAN-2026-11-26") and "R2" in report(app, "PLAN-2026-11-26")
    sell = app.db.one("SELECT * FROM orders WHERE side='SELL'")
    assert sell["status"] == "COMPLETE" and sell["qty"] == 710 and sell["rule"] == "R2"
    st = app.state.latest()
    assert st["totals"]["realized_pnl"] == pytest.approx(710 * (99.0 - 70.0) - sell["charges"], rel=1e-6)
    assert app.db.one("SELECT status FROM positions")["status"] == "CLOSED"
    assert st["nav_per_unit_eod"] > 100.0
    assert "place_limit_order" in sim.calls


def test_orders_disabled_is_shadow(env):
    app, sim, clock, _ = env
    app.settings.orders_enabled = False
    day(app, clock, MON)
    day(app, clock, date(2026, 11, 24))
    assert "approved (shadow, not sent)" in report(app, "EXECUTE-2026-11-24")
    assert not sim.orders and "place_limit_order" not in sim.calls


def test_execute_never_places_unplanned(env):
    app, sim, clock, _ = env
    day(app, clock, MON)
    app.settings.orders_enabled = True
    # PLAN at 08:30 sees PAUSED -> plans nothing; owner resumes before EXECUTE -> still nothing placed (Step 5a)
    app.state.set_control("PAUSED", "x")
    day(app, clock, date(2026, 11, 24), until="09:20")
    app.state.set_control("ACTIVE", "resumed")
    day(app, clock, date(2026, 11, 24), until="11:00")
    assert not sim.orders
    assert "not in today's PLAN" in report(app, "EXECUTE-2026-11-24")


def test_kill_cancels_and_places_nothing(env):
    app, sim, clock, _ = env
    day(app, clock, MON)
    day(app, clock, date(2026, 11, 24), until="11:00")              # order placed, not filled (ltp 70 < 70.35? fills)
    sim.orders[0]["status"] = "OPEN"
    cli(["kill", "--yes", "--note", "test"], app=app)
    day(app, clock, date(2026, 11, 24), until="12:00")
    assert sim.orders[0]["status"] == "CANCELLED"
    assert app.db.one("SELECT 1 FROM incidents WHERE code='KILL_CANCELLED'")


def test_paper_interlock_blocks_live_route(env):
    app, sim, clock, _ = env
    sim.analyzer = False                                             # OpenAlgo in LIVE while MODE=PAPER
    day(app, clock, MON)
    day(app, clock, date(2026, 11, 24))
    assert not sim.orders and app.db.one("SELECT 1 FROM incidents WHERE code='EXECUTION_BLOCKED'")


def test_ledger_write_failure_next_day_reconcile_only(env, monkeypatch):     # T17
    app, sim, clock, _ = env
    day(app, clock, MON)

    def boom(*a, **k):
        raise RuntimeError("disk full")
    monkeypatch.setattr(app.state, "write", boom)
    day(app, clock, date(2026, 11, 24), until="17:00")
    assert report(app, "CLOSE-2026-11-24").startswith("⚠️ LEDGER WRITE FAILED")
    monkeypatch.undo()
    day(app, clock, date(2026, 11, 25), until="11:00")
    assert "reconcile-only" in report(app, "PLAN-2026-11-25")


def test_dividend_register_keeps_nav(env):                                     # T7
    app, sim, clock, refdir = env
    day(app, clock, MON)
    day(app, clock, date(2026, 11, 24), hook=lambda now: sim.match() if now.hour == 10 else None)
    nav_before = app.state.latest()["nav_per_unit_eod"]
    wed = date(2026, 11, 25)
    write_ref(refdir, wed, corporate_actions=[{"symbol": "HDFCBANK", "kind": "DIVIDEND", "blackout": False,
                                               "ex_date": "2026-11-25", "subject": "Interim Dividend - Rs 5 Per Share"}])
    set_price(sim, 65.0, wed, app)                                   # ex-dividend drop of 5
    day(app, clock, wed)
    d = app.db.one("SELECT * FROM dividends")
    assert d["dps"] == 5.0 and d["amount"] == 5.0 * d["qty"]
    assert app.state.latest()["nav_per_unit_eod"] == pytest.approx(nav_before, rel=1e-3)


# ---------------------------------------------------------------- Phase 8 --
def test_claude_summary_number_guard():
    report_text = "HEADLINE: 1 order(s) placed.\nNAV/unit 101.2345 drawdown 0.00% cash ₹12,345.67"
    good = Claude("p", "m", transport=lambda body: {"content": [{"type": "text", "text":
                  "One order was placed. NAV per unit is 101.2345 and cash is 12,345.67."}]})
    s, status = checked_summary(good, report_text)
    assert status == "ok" and "101.2345" in s
    bad = Claude("p", "m", transport=lambda body: {"content": [{"type": "text", "text": "NAV rose 5% to 106.3."}]})
    assert checked_summary(bad, report_text) == (None, "discarded: numbers not in the report ['106.3', '5']")
    assert checked_summary(None, report_text) == (None, "disabled")

    def down(body):
        raise OSError("no network")
    assert checked_summary(Claude("p", "m", transport=down), report_text)[1] == "error: OSError"
    assert {"12345.67", "101.2345", "1"} <= numbers(report_text)


def test_claude_request_shape():
    seen = {}

    def t(body):
        seen.update(body)
        return {"content": [{"type": "text", "text": "ok"}]}
    Claude("proj", "claude-sonnet-4-5", transport=t).ask("sys", "hello")
    assert seen["anthropic_version"] == "vertex-2023-10-16" and seen["system"] == "sys"
    assert seen["messages"] == [{"role": "user", "content": "hello"}] and "model" not in seen


def test_corporate_action_parsing():
    from agent_trader.corporate_actions import dividend_per_share, entitlement_multiplier
    assert dividend_per_share("Interim Dividend - Rs 3.25 Per Share") == 3.25
    assert dividend_per_share("Final Dividend - Rs 5 Per Share / Special Dividend - Rs 2 Per Share") == 7.0
    assert dividend_per_share("Annual General Meeting") is None
    assert entitlement_multiplier("Bonus 1:1") == 2.0
    assert entitlement_multiplier("Bonus 2:5") == 1.4
    assert entitlement_multiplier("Face Value Split (Sub-Division) - From Rs 10/- Per Share To Re 1/- Per Share") == 10.0
    assert entitlement_multiplier("Dividend - Rs 2 Per Share") is None
