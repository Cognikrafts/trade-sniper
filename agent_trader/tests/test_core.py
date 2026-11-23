"""Calendar guard, reference reader, CONTROL/MACHINE STATE, settings, alerts."""
import json
from datetime import date

import pytest

from agent_trader.agents import reference
from agent_trader.agents.calendar_guard import TradingCalendar
from agent_trader.settings import ConfigError, load_settings
from agent_trader.state import StateStore
from tests.conftest import MON, write_snapshot


# ---------------------------------------------------------------- calendar --
def test_calendar_steps_0a_0c(tmp_path):
    p = tmp_path / "holidays.csv"
    p.write_text("date,description\n2026-12-25,Christmas\n2026-11-08,Muhurat trading special session\n")
    cal = TradingCalendar.from_csv(str(p))
    assert cal.status(date(2026, 11, 23)).trading
    assert cal.status(date(2026, 12, 25)).reason == "NSE trading holiday - market closed"          # T1
    assert cal.status(date(2026, 11, 8)).reason == "Special session - standby"
    assert "market closed" in cal.status(date(2026, 11, 21)).reason
    assert cal.status(date(2027, 1, 4)).reason == "Holiday calendar missing for 2027 - no run"   # T2
    assert not TradingCalendar.from_csv(str(tmp_path / "missing.csv")).status(MON).trading


def test_trading_day_arithmetic(cal):
    assert cal.prev_trading_day(MON) == date(2026, 11, 20)
    assert cal.next_trading_day(date(2026, 12, 24)) == date(2026, 12, 28)
    assert cal.add_trading_days(date(2026, 12, 23), 2) == date(2026, 12, 28)
    assert cal.add_trading_days(MON, -5) == date(2026, 11, 16)
    assert cal.trading_days_between(date(2026, 11, 20), MON) == 1
    assert cal.trading_days_between(MON, date(2026, 11, 20)) == -1


# --------------------------------------------------------------- reference --
def test_reference_complete(tmp_path):
    d = str(tmp_path)
    write_snapshot(d, MON)
    ref = reference.load(d, MON)
    assert ref.ok and ref.buys_allowed and ref.eod_date == "2026-11-20"
    assert ref.by_symbol["HDFCBANK"] == "INE040A01034" and ref.master["INE040A01034"]["series"] == "EQ"
    assert ref.surveillance == {"SMALLCO": ["ASM"]} and ref.suspended == {"OLDCO"}
    assert ref.bands[("SMALLCO", "BE")] == 5.0 and ref.high_52w["HDFCBANK"] == 150.0


def test_reference_fail_closed(tmp_path):
    d = str(tmp_path)
    assert not reference.load(d, MON).ok                                          # missing
    write_snapshot(d, MON, complete=False, failed=["asm"])
    ref = reference.load(d, MON)
    assert not ref.buys_allowed and "failed ['asm']" in ref.reason and ref.master   # master still usable
    p = tmp_path / f"reference_snapshot_{MON}.json"
    doc = json.loads(p.read_text())
    doc["meta"]["trade_date"] = "2026-11-20"
    p.write_text(json.dumps(doc))
    assert "not 2026-11-23" in reference.load(d, MON).reason
    doc["meta"]["version"] = 99
    p.write_text(json.dumps(doc))
    assert "unknown snapshot version" in reference.load(d, MON).reason
    p.write_text("{broken")
    assert "unreadable" in reference.load(d, MON).reason


def test_master_loader_uses_recent_snapshot(tmp_path, clock):
    write_snapshot(str(tmp_path), date(2026, 11, 20))
    assert "INE040A01034" in reference.master_loader(str(tmp_path), clock)()
    assert reference.master_loader(str(tmp_path / "x"), clock)() is None


# ------------------------------------------------------------------- state --
def test_init_is_paused_and_idempotent(state, db):
    assert state.control()["strategy_state"] == "PAUSED"
    state.init()
    assert db.one("SELECT COUNT(*) n FROM machine_state")["n"] == 1
    assert state.check() == []


def test_invalid_control_treated_as_paused(state, db):
    db.x("UPDATE control SET strategy_state='GO GO GO' WHERE id=1")
    c = state.control()
    assert c["strategy_state"] == "PAUSED" and not c["valid"]
    with pytest.raises(ValueError):
        state.set_control("YOLO", "x")


def test_state_write_increments_and_reads_back(state):
    st = state.latest()
    w = state.write(dict(st, strategy_cash=1000.0), "CLOSE-2026-11-23")
    assert w["state_seq"] == 1 and state.latest()["strategy_cash"] == 1000.0 and state.check() == []


def test_g13_hand_edit_without_owner_note_stops(state, db, alerts, clock):
    st = state.latest()
    st2 = dict(st, state_seq=1, strategy_cash=999999.0)
    db.x("INSERT INTO machine_state VALUES(1,'hand',?,?)", "2026-11-23T08:00:00+05:30", json.dumps(st2))
    assert any("G13" in p for p in state.check())                                  # T18
    clock.advance(minutes=1)
    alerts.incident("WARN", "OWNER_EDIT", "fixed cash after bank transfer", dedupe=False)
    assert state.check() == []


def test_g14_version_mismatch_stops(state, db):
    st = dict(state.latest(), rulebook_version="RULEBOOK-IN v0.9")
    db.x("UPDATE machine_state SET state_json=? WHERE state_seq=0", json.dumps(st))
    assert any("G14" in p for p in state.check())                                  # T19


def test_unparseable_state_stops(db, clock):
    s = StateStore(db, clock)
    s.init()
    db.x("UPDATE machine_state SET state_json='{oops' WHERE state_seq=0")
    assert "cannot be parsed" in s.check()[0]


# ---------------------------------------------------------------- settings --
def test_settings_live_locked_and_validation():
    with pytest.raises(ConfigError, match="LIVE_ENABLED"):
        load_settings({"MODE": "LIVE"})
    with pytest.raises(ConfigError):
        load_settings({"MODE": "paperish"})
    with pytest.raises(ConfigError):
        load_settings({"WATCHLIST_SOURCE": "gcs"})
    s = load_settings({"OPENALGO_API_KEY": "k", "WATCHLIST_BUCKET": "b", "DATA_DIR": "/tmp/x"})
    assert (s.mode, s.watchlist_source, s.openalgo_api_key) == ("PAPER", "gcs", "k")
    assert s.params["strategy_tag"] == "DIPREC_IN_v1" and s.db_path.endswith("agent_trader.sqlite")


# ------------------------------------------------------------------ alerts --
def test_incidents_deduplicated_and_sent(alerts, db):
    sent = []
    alerts.poster = lambda text: sent.append(text) or True
    assert alerts.incident("WARN", "X", "same message")
    assert not alerts.incident("WARN", "X", "same message")
    alerts.incident("INFO", "Y", "quiet")
    assert len(sent) == 1 and db.one("SELECT COUNT(*) n FROM incidents")["n"] == 2


def test_alert_failure_never_raises(alerts):
    def boom(text):
        raise ConnectionError("telegram down")
    alerts.poster = boom
    assert alerts.incident("CRITICAL", "Z", "still recorded")
