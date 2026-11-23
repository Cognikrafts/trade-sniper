"""End-to-end through the orchestrator with SimBroker: PLAN / EXECUTE (shadow) / MONITOR / CLOSE,
crash recovery, bookkeeping and the golden scenarios this phase covers (T1-T3, T8, T9, T12, T16, T22)."""
import os
from datetime import date, timedelta

import pytest

from agent_trader.app import build
from agent_trader.agents.watchlist import DirSource
from agent_trader.broker.sim import SimBroker
from agent_trader.cli import main as cli
from agent_trader.clock import FixedClock
from agent_trader.orchestrator import Orchestrator
from agent_trader.settings import load_settings
from tests.conftest import MON, ist, write_snapshot

GOOD = ("symbol,isin,sector,theme,status,score\n"
        "HDFCBANK,INE040A01034,BANK,CREDIT,ACTIVE,0.8\nTATAPOWER,INE245A01021,POWER,AI_CAPEX,ACTIVE,0.7\n")


def candles(end: date, n=260, close=100.0, high=None):
    out, d = [], end
    while len(out) < n:
        if d.weekday() < 5:
            out.append({"date": d.isoformat(), "open": close, "high": high or close * 1.01, "low": close * 0.99,
                        "close": close, "volume": 2_000_000})
        d -= timedelta(days=1)
    return list(reversed(out))


@pytest.fixture
def env(tmp_path):
    hol = tmp_path / "holidays.csv"
    hol.write_text("date,description\n2026-12-25,Christmas\n")
    refdir = str(tmp_path / "refdata")
    for d in (date(2026, 11, 20), MON, date(2026, 11, 24), date(2026, 11, 25), date(2026, 11, 26)):
        write_snapshot(refdir, d)
    s = load_settings({"BROKER": "sim", "DATA_DIR": str(tmp_path / "data"), "HOLIDAYS_FILE": str(hol),
                       "NSE_DATA_REFDATA_DIR": refdir, "WATCHLIST_DIR": str(tmp_path / "bucket")})
    clock = FixedClock(ist(2026, 11, 23, 8, 0))
    sim = SimBroker(cash=100000)
    for sym in ("HDFCBANK", "TATAPOWER", "INFY", "RELIANCE"):
        sim.history[sym] = candles(date(2026, 11, 27))
        sim.quote[sym] = {"ltp": 100.0, "open": 100.0, "prev_close": 100.0}
    sim.quote["NIFTY"] = {"ltp": 24000, "prev_close": 24100}
    sim.quote["INDIAVIX"] = {"ltp": 13.5}
    app = build(s, clock, broker=sim, watch_source=DirSource(str(tmp_path / "bucket")))
    os.makedirs(tmp_path / "bucket" / "inbox", exist_ok=True)
    (tmp_path / "bucket" / "inbox" / "watchlist_2026-11-20.csv").write_text(GOOD)
    return app, sim, clock


def run_day(app, clock, d: date, until="17:00"):
    """Drive the loop through a trading day at 20-minute steps."""
    clock.set(ist(d.year, d.month, d.day, 7, 50))
    h, m = (int(x) for x in until.split(":"))
    end = ist(d.year, d.month, d.day, h, m)
    done = []
    while clock.now() <= end:
        done += app.orchestrator.tick()
        clock.advance(minutes=20)
    return done


def runs(app):
    return {r["run_id"]: r["status"] for r in app.db.q("SELECT run_id, status FROM runs")}


def test_orchestrator_requires_read_only_broker(env):
    app, sim, clock = env
    with pytest.raises(TypeError):
        Orchestrator(app.settings, app.db, clock, app.alerts, app.state, app.calendar, sim, app.intake)


def test_full_shadow_day(env):
    app, sim, clock = env
    done = run_day(app, clock, MON)
    assert "watchlist" in done and done.count("PLAN") == 1 and done.count("CLOSE") == 1
    assert runs(app) == {"PLAN-2026-11-23": "DONE", "EXECUTE-2026-11-23": "DONE", "CLOSE-2026-11-23": "DONE"}
    assert "place_limit_order" not in sim.calls and "cancel_order" not in sim.calls      # never in this phase
    plan = app.db.one("SELECT body FROM reports WHERE run_id='PLAN-2026-11-23'")["body"]
    assert "HEADLINE: PAUSED. Report only." in plan                     # CONTROL starts PAUSED (init)
    app.state.set_control("ACTIVE", "test")
    run_day(app, clock, date(2026, 11, 24), until="09:00")
    plan2 = app.db.one("SELECT body FROM reports WHERE run_id='PLAN-2026-11-24'")["body"]
    assert "HEADLINE: No action today." in plan2 and "orders DISABLED (shadow)" in plan2
    assert "WATCHLIST: v1 as of 2026-11-20" in plan and "REFERENCE DATA: complete" in plan
    assert "HONESTY:" in plan and "not investment advice" in plan
    snap = app.db.snapshot("PLAN-2026-11-23", "market")
    h = snap["isins"]["INE040A01034"]
    assert h["candles_count"] >= 252 and h["prev_close"] == 100.0 and h["close_official"] == 100.0
    assert h["high_52w_src1"] == pytest.approx(101.0) and h["high_52w_src2"] == 150.0
    assert h["high_52w_xcheck"] is False and "52w high mismatch" in h["issues"][0]       # P29 measured
    assert snap["nifty50_chg_pct"] == pytest.approx(24000 / 24100 - 1) and snap["india_vix"] == 13.5
    st = app.state.latest()
    assert st["state_seq"] == 1 and st["last_close_date"] == "2026-11-23" and st["written_by"] == "CLOSE-2026-11-23"
    assert app.state.check() == []


def test_holiday_and_weekend_standby(env):
    app, sim, clock = env
    for d in (date(2026, 12, 25), date(2026, 11, 28)):
        assert set(run_day(app, clock, d)) <= {"standby", "watchlist"}                      # T1
    assert not runs(app)


def test_missing_year_is_critical(env):
    app, sim, clock = env
    run_day(app, clock, date(2027, 1, 4), until="09:00")                                     # T2
    r = app.db.one("SELECT level, message FROM incidents WHERE code='STANDBY'")
    assert r["level"] == "CRITICAL" and "missing for 2027" in r["message"]


def test_login_needed(env):
    app, sim, clock = env
    sim.session = False
    run_day(app, clock, MON, until="09:00")                                                  # T3
    rep = app.db.one("SELECT headline FROM reports WHERE run_id='PLAN-2026-11-23'")["headline"]
    assert rep.startswith("LOGIN NEEDED")
    assert app.db.one("SELECT 1 FROM incidents WHERE code='LOGIN_NEEDED' AND level='CRITICAL'")


def test_refdata_missing_blocks_buys_flag(env, tmp_path):
    app, sim, clock = env
    os.remove(os.path.join(app.settings.refdata_dir, f"reference_snapshot_{MON}.json"))
    run_day(app, clock, MON, until="09:00")
    rep = app.db.one("SELECT body FROM reports WHERE run_id='PLAN-2026-11-23'")["body"]
    assert "REFERENCE DATA: NOT complete - no new buys today" in rep


def test_crash_recovery_resumes_once(env):
    app, sim, clock = env
    clock.set(ist(2026, 11, 23, 8, 40))
    app.db.x("INSERT INTO runs(run_id,kind,trade_date,status,started_at) VALUES('PLAN-2026-11-23','PLAN',"
             "'2026-11-23','RUNNING','x')")
    assert app.orchestrator.recover() == ["PLAN-2026-11-23"]
    app.orchestrator.tick()
    assert runs(app)["PLAN-2026-11-23"] == "DONE"
    app.orchestrator.tick()
    assert app.db.one("SELECT COUNT(*) n FROM reports WHERE run_id='PLAN-2026-11-23'")["n"] == 1


def test_failed_run_not_retried(env, monkeypatch):
    app, sim, clock = env
    monkeypatch.setattr(app.orchestrator.md, "snapshot", lambda *a, **k: 1 / 0)
    run_day(app, clock, MON, until="09:10")
    assert runs(app)["PLAN-2026-11-23"] == "FAILED"
    assert app.db.one("SELECT 1 FROM incidents WHERE code='RUN_FAILED'")
    assert "EXECUTE-2026-11-23" not in runs(app)                       # no PLAN -> no EXECUTE


def test_continuity_missed_close_then_auto_pause(env):
    app, sim, clock = env
    run_day(app, clock, MON)
    app.state.set_control("ACTIVE", "test")
    run_day(app, clock, date(2026, 11, 24), until="09:20")              # PLAN only, no CLOSE on Tue
    run_day(app, clock, date(2026, 11, 25), until="09:20")              # T16: reconcile-only
    rec = app.db.snapshot("PLAN-2026-11-25", "recon")
    assert rec["reconcile_only"] and rec["missed_days"] == 1
    run_day(app, clock, date(2026, 11, 26), until="09:20")              # 2 missed -> PAUSED (G6)
    assert app.state.control()["strategy_state"] == "PAUSED"
    assert app.db.one("SELECT 1 FROM incidents WHERE code='AUTO_PAUSED'")


def test_unknown_holding_and_cash_short(env):
    app, sim, clock = env
    sim.holdings_qty["RELIANCE"] = 10                                   # T9 / 1g: not placed by the strategy
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-23','DEPOSIT',50000,'PENDING')")
    run_day(app, clock, MON)
    st = app.state.latest()
    assert st["strategy_cash"] == 50000 and st["units_outstanding"] == pytest.approx(500.0)
    assert st["nav_per_unit_eod"] == pytest.approx(100.0) and st["peak_nav_per_unit"] == pytest.approx(100.0)
    rec = app.db.snapshot("PLAN-2026-11-23", "recon")
    assert rec["unknown_holdings"] == [{"symbol": "RELIANCE", "isin": "INE002A01018", "qty": 10}]
    sim.cash = 10000                                                    # cash moved out of the strategy
    run_day(app, clock, date(2026, 11, 24), until="09:20")
    rec = app.db.snapshot("PLAN-2026-11-24", "recon")
    assert not rec["cash"]["ok"] and app.db.one("SELECT 1 FROM incidents WHERE code='CASH_SHORT'")


def test_deposit_not_applied_without_broker_cash(env):
    app, sim, clock = env
    sim.cash = 1000
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-23','DEPOSIT',50000,'PENDING')")
    run_day(app, clock, MON)                                            # T8-like: no unexplained cash use
    assert app.state.latest()["strategy_cash"] == 0
    assert app.db.one("SELECT status FROM capital_flows")["status"] == "PENDING"
    assert app.db.one("SELECT 1 FROM incidents WHERE code='DEPOSIT_PENDING'")


def _place_ours(app, sim, isin, symbol, side, qty, price, d=MON, rule="R1"):
    """Simulates what the execution agent (Phase 6) will record: intent + broker order."""
    r = sim.place_limit_order(symbol, side, qty, price, "DIPREC_IN_v1")
    app.db.x("INSERT INTO orders(intent_id,run_id,trade_date,isin,symbol,side,qty,limit_price,rule,status,"
             "broker_order_id,sector,theme,ref_high_52w,created_at) VALUES(?,?,?,?,?,?,?,?,?,'PLACED',?,?,?,?,?)",
             f"I-{r.order_id}", f"EXECUTE-{d}", d.isoformat(), isin, symbol, side, qty, price, rule, r.order_id,
             "BANK", "CREDIT", 150.0, "x")
    return r.order_id


def test_bookkeeping_fills_lots_nav_and_reconcile_next_day(env):
    app, sim, clock = env
    sim.cash = 100000
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-20','DEPOSIT',100000,'PENDING')")
    run_day(app, clock, MON, until="10:40")
    _place_ours(app, sim, "INE040A01034", "HDFCBANK", "BUY", 10, 100.5)
    sim.quote["HDFCBANK"]["ltp"] = 100.0
    sim.match(partial={"SIM000001": 6})                                 # T12: partial fill
    sim.expire_day()
    run_day(app, clock, MON)                                            # CLOSE books the 6
    lots = app.db.q("SELECT qty, price FROM lots WHERE isin='INE040A01034'")
    assert [(r["qty"], r["price"]) for r in lots] == [(6, 100.0)]
    o = app.db.one("SELECT filled_qty, avg_price, charges FROM orders")
    assert o["filled_qty"] == 6 and o["avg_price"] == 100.0 and o["charges"] > 0
    st = app.state.latest()
    assert st["strategy_cash"] == pytest.approx(100000 - 600 - o["charges"])
    assert st["total_value_eod"] == pytest.approx(st["strategy_cash"] + 600)          # valued at today's close 100
    pos = app.db.one("SELECT * FROM positions WHERE isin='INE040A01034'")
    assert (pos["first_entry_price"], pos["ref_high_52w_at_entry"], pos["status"]) == (100.0, 150.0, "ACTIVE")
    # re-running the CLOSE booking is idempotent
    assert app.orchestrator.books.book_fills(sim.tradebook(), MON, "again")["booked"] == 0
    # next day: holdings 6 == ledger 6 (T1 lot) -> OK
    run_day(app, clock, date(2026, 11, 24), until="09:20")
    rec = app.db.snapshot("PLAN-2026-11-24", "recon")
    assert rec["positions"][0]["matched_as"] == "settled+t1" and rec["positions"][0]["status"] == "ACTIVE"


def test_quantity_mismatch_freezes_and_owner_confirms(env):
    app, sim, clock = env
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-20','DEPOSIT',100000,'PENDING')")
    run_day(app, clock, MON, until="10:40")
    _place_ours(app, sim, "INE040A01034", "HDFCBANK", "BUY", 10, 100.5)
    sim.match()
    run_day(app, clock, MON)
    sim.holdings_qty["HDFCBANK"] = 15                                   # T9: owner bought 5 manually
    run_day(app, clock, date(2026, 11, 24), until="09:20")
    assert app.db.one("SELECT status FROM positions")["status"] == "FROZEN_UNEXPLAINED"
    assert app.db.one("SELECT level FROM incidents WHERE code='FROZEN_UNEXPLAINED'")["level"] == "CRITICAL"
    cli(["confirm-position", "INE040A01034", "15", "owner bought 5 by mistake"], app=app)
    assert app.db.one("SELECT status FROM positions")["status"] == "ACTIVE"
    assert app.db.one("SELECT SUM(qty) q FROM lots")["q"] == 15


def test_bonus_mismatch_is_frozen_ca(env):
    app, sim, clock = env
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-20','DEPOSIT',100000,'PENDING')")
    run_day(app, clock, MON, until="10:40")
    oid = _place_ours(app, sim, "INE009A01021", "INFY", "BUY", 10, 100.5)
    sim.quote["INFY"]["ltp"] = 100.0
    sim.match()
    run_day(app, clock, MON)
    assert oid
    clock.set(ist(2026, 11, 25, 7, 0))
    sim.holdings_qty["INFY"] = 20                                       # bonus 1:1 ex 2026-11-25 (snapshot CA)
    run_day(app, clock, date(2026, 11, 25), until="09:20")
    assert app.db.one("SELECT status FROM positions WHERE isin='INE009A01021'")["status"] == "FROZEN_CA"   # T5


def test_drawdown_caution_then_pause(env):
    app, sim, clock = env
    app.state.set_control("ACTIVE", "test")
    app.db.x("INSERT INTO capital_flows(requested_date,kind,amount,status) VALUES('2026-11-20','DEPOSIT',10000,'PENDING')")
    sim.cash = 10000
    run_day(app, clock, MON, until="10:40")
    _place_ours(app, sim, "INE040A01034", "HDFCBANK", "BUY", 90, 100.5)
    sim.match()
    run_day(app, clock, MON)                                            # peak set at today's NAV
    assert app.state.control()["strategy_state"] == "ACTIVE"
    sim.history["HDFCBANK"] = [dict(c, close=85.0) if c["date"] == "2026-11-24" else c
                               for c in sim.history["HDFCBANK"]]
    run_day(app, clock, date(2026, 11, 24))                             # ~ -13.5% of TV -> CAUTION
    assert app.state.control()["strategy_state"] == "CAUTION"
    sim.history["HDFCBANK"] = [dict(c, close=70.0) if c["date"] == "2026-11-25" else c
                               for c in sim.history["HDFCBANK"]]
    run_day(app, clock, date(2026, 11, 25))                             # T22 ~ -27% -> PAUSED, no auto resume
    assert app.state.control()["strategy_state"] == "PAUSED"
    assert app.db.one("SELECT 1 FROM incidents WHERE code='DRAWDOWN_PAUSED'")


def test_foreign_trades_reported_not_booked(env):
    app, sim, clock = env
    run_day(app, clock, MON, until="10:40")
    sim.place_limit_order("RELIANCE", "BUY", 1, 101, "MANUAL")          # someone else's order
    sim.match()
    run_day(app, clock, MON)
    assert app.db.one("SELECT COUNT(*) n FROM lots")["n"] == 0
    assert app.db.one("SELECT 1 FROM incidents WHERE code='FOREIGN_TRADES'")


def test_cli_controls(env, capsys):
    app, sim, clock = env
    cli(["pause", "holiday trip"], app=app)
    assert app.state.control()["strategy_state"] == "PAUSED"
    with pytest.raises(SystemExit, match="--yes"):
        cli(["resume"], app=app)
    cli(["resume", "--yes"], app=app)
    assert app.state.control()["strategy_state"] == "ACTIVE"
    cli(["kill", "--yes", "--note", "panic"], app=app)
    assert app.state.control()["strategy_state"] == "KILL"
    cli(["deposit", "25000", "--note", "first"], app=app)
    assert app.db.one("SELECT kind, amount, status FROM capital_flows")["status"] == "PENDING"
    cli(["watchlist", "--poll"], app=app)
    cli(["watchlist"], app=app)
    assert "HDFCBANK" in capsys.readouterr().out
    cli(["run", "PLAN", "--date", "2026-11-23"], app=app)
    assert runs(app)["PLAN-2026-11-23"] == "DONE"
    cli(["rerun", "PLAN-2026-11-23"], app=app)
    assert "PLAN-2026-11-23" not in runs(app)
    cli(["status"], app=app)
    cli(["export", str(os.path.join(app.settings.data_dir, "export"))], app=app)
    assert os.path.exists(os.path.join(app.settings.data_dir, "export", "watchlists.csv"))
