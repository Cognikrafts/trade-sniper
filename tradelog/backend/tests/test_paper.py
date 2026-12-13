"""Paper trading: watchlist loading, executor rules, external calls with approval, ledger.
Run with the other tests:  cd backend && pytest -q"""
import csv
import os
from datetime import date, datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import (ExternalFile, Fill, JournalTrade, PaperEvent, PaperPlan, Strategy,  # noqa: E402
                        SyncLog, TradeReview)

RUN = "2026-12-11"           # Friday: pipeline run date
MON = date(2026, 12, 14)     # first session the plans trade


def at(d: date, hh: int, mm: int) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm)


class FakeOA:
    def __init__(self, analyzer=True):
        self.analyzer, self.ltp, self.orders = analyzer, {}, []

    def analyzer_mode(self):
        return self.analyzer

    def quotes(self, symbols, exchange=None):
        return {s: self.ltp[s] for s in symbols if s in self.ltp}

    def place_market(self, symbol, action, qty, strategy, exchange=None):
        from app.openalgo_client import NotPaperMode
        if not self.analyzer:
            raise NotPaperMode("OpenAlgo is NOT in Analyzer mode")
        oid = f"OA{len(self.orders) + 1}"
        self.orders.append({"orderid": oid, "symbol": symbol, "action": action, "quantity": qty,
                            "average_price": self.ltp[symbol], "strategy": strategy, "exchange": "NSE",
                            "product": "CNC", "timestamp": "2026-12-14 10:00:00"})
        return oid

    def order_status(self, oid, strategy):
        o = next(o for o in self.orders if o["orderid"] == oid)
        return {"average_price": o["average_price"], "order_status": "complete"}

    def tradebook(self):
        return list(self.orders)

    def positionbook(self):
        return []

    def holdings(self):
        net = {}
        for o in self.orders:
            net[o["symbol"]] = net.get(o["symbol"], 0) + (o["quantity"] if o["action"] == "BUY" else -o["quantity"])
        return [{"symbol": s, "quantity": q} for s, q in net.items() if q]


PLAN_COLS = ["symbol", "list", "macro_action", "order", "close", "entry", "max_buy", "sl", "t1", "t2", "p_t1",
             "exp_days_t1", "after_t1", "final_qty", "final_qty_t1", "atr", "regime", "M", "light", "name"]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    Base.metadata.create_all(engine)
    db = SessionLocal()
    for m in (PaperEvent, PaperPlan, ExternalFile, TradeReview, JournalTrade, Fill, SyncLog):
        db.query(m).delete()
    db.query(Strategy).filter(Strategy.name.like("WL-%") | Strategy.name.like("EXT-%")).delete(
        synchronize_session=False)
    db.commit()
    wl = tmp_path / "market_data"
    (wl / RUN).mkdir(parents=True)
    (wl / "reference").mkdir()
    with open(wl / "reference" / "EQUITY_L.csv", "w", newline="") as f:
        f.write("SYMBOL,NAME OF COMPANY, SERIES\nAAA,Alpha Industries Ltd,EQ\nBBB,Beta Motors Ltd,EQ\n"
                "CCC,Gamma Pharma Ltd,EQ\nDDD,Delta Steel Ltd,EQ\n")
    rows = [
        dict(symbol="AAA", list="top15", macro_action="TAKE", order="LIMIT", close=105, entry=100, max_buy="",
             sl=95, t1=102, t2=110, p_t1=0.72, exp_days_t1=2, after_t1="breakeven", final_qty=10, final_qty_t1=5,
             atr=3, regime="neutral", M=52, light="AMBER", name="Alpha Industries Ltd"),
        dict(symbol="BBB", list="fresh", macro_action="TAKE_REDUCED", order="MARKET", close=200, entry=200,
             max_buy=201, sl=190, t1=204, t2=220, p_t1=0.7, exp_days_t1=2, after_t1="trail", final_qty=6,
             final_qty_t1=3, atr=5, regime="neutral", M=52, light="AMBER", name="Beta Motors Ltd"),
        dict(symbol="CCC", list="top15", macro_action="WATCH", order="LIMIT", close=50, entry=48, max_buy="",
             sl=45, t1=49, t2=55, p_t1=0.7, exp_days_t1=2, after_t1="breakeven", final_qty=3, final_qty_t1=2,
             atr=1, regime="neutral", M=52, light="AMBER", name="Gamma Pharma Ltd"),
    ]
    with open(wl / RUN / "trade_plan.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PLAN_COLS)
        w.writeheader()
        w.writerows(rows)
    monkeypatch.setattr(settings, "watchlist_dir", str(wl))
    monkeypatch.setattr(settings, "ledger_dir", str(tmp_path / "ledger"))
    monkeypatch.setattr(settings, "state_dir", str(tmp_path / "state"))
    monkeypatch.setattr(settings, "external_calls_dir", str(tmp_path / "ext"))
    monkeypatch.setattr(settings, "external_calls_bucket", "")
    monkeypatch.setattr(settings, "slippage_bps", 0.0)
    monkeypatch.setattr(settings, "round_trip_cost_pct", 0.0)
    import app.external_calls as ec
    monkeypatch.setattr(ec, "_store", None)
    from app import paper
    paper._names.cache_clear()
    yield db
    db.close()


def tick(db, oa, d, hh, mm, **ltp):
    from app.paper import Executor
    oa.ltp.update(ltp)
    return Executor(db, oa, now=at(d, hh, mm)).tick()


def test_watchlist_loads_without_approval_and_calls_message(env):
    from app import paper
    db = env
    res = paper.load_watchlist(db, MON)
    assert res["loaded"] == 2 and res["run_date"] == RUN          # WATCH row not taken
    assert paper.load_watchlist(db, MON)["loaded"] == 0            # idempotent
    a = db.get(PaperPlan, f"WL:{RUN}:AAA:top15")
    assert a.status == "PENDING" and a.strategy == "WL-top15-breakeven" and a.entry_window == 5
    b = db.get(PaperPlan, f"WL:{RUN}:BBB:fresh")
    assert b.entry_window == 1 and b.after_t1 == "trail"
    msg = paper.calls_message(db, MON)
    assert "Alpha Industries Ltd" in msg and "Beta Motors Ltd" in msg and "CCC" not in msg


def test_limit_t1_then_breakeven_stop_with_shadows(env):
    from app import paper
    db, oa = env, FakeOA()
    paper.load_watchlist(db, MON)
    tick(db, oa, MON, 9, 15, AAA=101, BBB=205)          # AAA above limit; BBB above max_buy
    a = db.get(PaperPlan, f"WL:{RUN}:AAA:top15")
    assert a.status == "PENDING" and not oa.orders
    tick(db, oa, MON, 9, 40, AAA=99.5, BBB=205)          # limit touched -> buy 10
    assert a.status == "OPEN" and a.entry_price == 99.5 and a.open_qty == 10
    tick(db, oa, MON, 11, 0, AAA=102.5, BBB=205)         # T1 -> sell 5
    assert a.status == "T1_DONE" and a.open_qty == 5 and a.first_hit == "t1"
    tick(db, oa, MON, 13, 0, AAA=96, BBB=205)            # same day: stop still the original 95
    assert a.status == "T1_DONE"
    paper.end_of_day(db, MON)                              # stop -> entry for tomorrow; BBB (MARKET) expires
    assert a.current_sl == 99.5
    b = db.get(PaperPlan, f"WL:{RUN}:BBB:fresh")
    assert b.status == "EXPIRED"
    tue = date(2026, 12, 15)
    tick(db, oa, tue, 9, 15, AAA=99.4)                     # breakeven stop
    assert a.status == "CLOSED" and a.exit_reason == "breakeven_stop"
    r = paper.plan_result(a)
    assert r["realised"] == pytest.approx(5 * (102.5 - 99.5) + 5 * (99.4 - 99.5))
    sh = paper.shadow_R(a)
    risk = 99.5 - 95
    assert sh["breakeven"] == pytest.approx((0.5 * 3 + 0.5 * -0.1) / risk, abs=1e-3)
    # t1 rule: stop at 102 from Tuesday -> exits at the 99.4 print too (gap below the stop)
    assert sh["t1"] == pytest.approx((0.5 * 3 + 0.5 * -0.1) / risk, abs=1e-3)
    assert [o["action"] for o in oa.orders] == ["BUY", "SELL", "SELL"]


def test_sl_first_t2_and_time_exit(env, monkeypatch):
    from app import paper
    db, oa = env, FakeOA()
    paper.load_watchlist(db, MON)
    tick(db, oa, MON, 9, 15, AAA=99, BBB=200.5)            # both fill
    tick(db, oa, MON, 10, 0, AAA=94.9, BBB=204.5)          # AAA stopped; BBB T1
    a, b = db.get(PaperPlan, f"WL:{RUN}:AAA:top15"), db.get(PaperPlan, f"WL:{RUN}:BBB:fresh")
    assert a.status == "CLOSED" and a.exit_reason == "sl" and a.first_hit == "sl"
    assert b.status == "T1_DONE"
    tick(db, oa, MON, 11, 0, BBB=221)                      # T2
    assert b.status == "CLOSED" and b.exit_reason == "t2" and b.t2_time
    # time exit: a fresh plan held for paper_max_hold sessions
    monkeypatch.setattr(settings, "paper_max_hold", 2)
    db.add(PaperPlan(plan_id="WL:x:DDD:top15", kind="WL", source="pipeline", list="top15", strategy="WL-top15-t1",
                     run_date=date(2026, 12, 10), created_at=at(MON, 8, 0), symbol="DDD", order_type="LIMIT",
                     entry=50, sl=45, t1=53, t2=60, qty=4, qty_t1=2, after_t1="t1", status="PENDING",
                     current_sl=45, entry_window=5))
    db.commit()
    tick(db, oa, MON, 12, 0, DDD=50)
    paper.end_of_day(db, MON)
    paper.end_of_day(db, date(2026, 12, 15))
    d = db.get(PaperPlan, "WL:x:DDD:top15")
    assert d.sessions_held == 2
    tick(db, oa, date(2026, 12, 16), 15, 0, DDD=51)
    assert d.status == "OPEN"
    tick(db, oa, date(2026, 12, 16), 15, 21, DDD=51)
    assert d.status == "CLOSED" and d.exit_reason == "time"


def test_no_orders_unless_analyzer_mode(env):
    from app import paper
    db, oa = env, FakeOA(analyzer=False)
    paper.load_watchlist(db, MON)
    res = tick(db, oa, MON, 9, 30, AAA=99, BBB=200)
    assert "Analyzer" in res["blocked"] and not oa.orders
    assert db.get(PaperPlan, f"WL:{RUN}:AAA:top15").status == "PENDING"
    assert db.query(PaperEvent).filter(PaperEvent.kind == "ERROR").count() == 1


def _ext_csv(rows):
    head = "symbol,close,entry,max_buy,sl,t1,t2\n"
    return (head + "\n".join(rows) + "\n").encode()


def test_external_calls_need_approval(env, monkeypatch):
    from app import external_calls as ec, paper, telegram_bot
    db, oa = env, FakeOA()
    inbox = os.path.join(settings.external_calls_dir, "inbox")
    os.makedirs(inbox)
    with open(os.path.join(inbox, "brokerA.csv"), "wb") as f:
        f.write(_ext_csv(["CCC,50,50,51,47,53,58", "ZZZ,10,10,10.5,9,11,12", "DDD,80,80,81,82,85,90"]))
    files = ec.scan_inbox(db)
    assert len(files) == 1 and not os.listdir(inbox)
    f = files[0]
    assert f.status == "AWAITING" and f.n_valid == 1 and f.n_rejected == 2 and f.source == "brokerA"
    assert any("ZZZ" in e and "not an NSE" in e for e in f.errors) and any("sl must be below" in e for e in f.errors)
    assert os.path.exists(os.path.join(settings.external_calls_dir, *f.stored_as.split("/")))
    p = db.query(PaperPlan).filter(PaperPlan.external_file_id == f.id).one()
    assert p.status == "AWAITING_APPROVAL" and p.strategy == "EXT-brokerA" and p.name == "Gamma Pharma Ltd"
    msg = ec.approval_message(db, f)
    assert "Gamma Pharma Ltd" in msg and "Rejected rows (2)" in msg
    assert ec.buttons(f)["inline_keyboard"][0][0]["callback_data"] == f"ext:approve:{f.id}"

    tick(db, oa, MON, 9, 30, CCC=50)                       # not approved -> nothing traded
    assert not oa.orders and p.status == "AWAITING_APPROVAL"

    # a button from another chat does nothing; the owner's approves
    monkeypatch.setattr(settings, "telegram_bot_token", "x")
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    calls = []
    monkeypatch.setattr(telegram_bot, "_call", lambda method, timeout=15, **kw: calls.append((method, kw)) or {})
    cq = {"id": "c1", "data": f"ext:approve:{f.id}", "message": {"chat": {"id": 7}, "message_id": 5, "text": "x"}}
    telegram_bot.handle_update({"update_id": 1, "callback_query": cq})
    db.refresh(p)
    assert p.status == "AWAITING_APPROVAL" and not calls
    cq["message"]["chat"]["id"] = 42
    telegram_bot.handle_update({"update_id": 2, "callback_query": cq})
    db.refresh(p)
    db.refresh(f)
    assert p.status == "PENDING" and f.status == "APPROVED" and f.stored_as.startswith("processed/")
    assert [c[0] for c in calls] == ["answerCallbackQuery", "editMessageText"]
    tick(db, oa, MON, 9, 35, CCC=50.5)
    assert p.status == "OPEN" and oa.orders[-1]["strategy"] == "EXT-brokerA"

    # second file sent as a Telegram document: rejected with /reject
    sent = []
    monkeypatch.setattr(telegram_bot, "send", lambda text, chat_id=None, reply_markup=None: sent.append(
        (text, reply_markup)) or 99)
    monkeypatch.setattr(telegram_bot, "download_file", lambda fid: _ext_csv(["DDD,80,80,81,76,84,90"]))
    telegram_bot.handle_update({"update_id": 3, "message": {"chat": {"id": 42}, "date": 0, "document": {
        "file_id": "F1", "file_name": "brokerB.csv", "file_size": 100}}})
    f2 = db.query(ExternalFile).filter(ExternalFile.source == "brokerB").one()
    assert f2.via == "telegram" and f2.telegram_message_id == 99 and sent[-1][1] is not None
    assert "Delta Steel Ltd" in sent[-1][0]
    telegram_bot.handle_update({"update_id": 4, "message": {"chat": {"id": 42}, "date": 2e9, "text": f"/reject {f2.id}"}})
    db.refresh(f2)
    assert f2.status == "REJECTED" and "Rejected" in sent[-1][0]
    p2 = db.query(PaperPlan).filter(PaperPlan.external_file_id == f2.id).one()
    assert p2.status == "CANCELLED"

    # a third file nobody approves expires after valid_days sessions
    f3 = ec.ingest(db, _ext_csv(["DDD,80,80,81,76,84,90"]).replace(b"t2\n", b"t2,valid_days\n").replace(
        b"90\n", b"90,2\n"), "brokerC.csv", "api")
    assert f3.valid_days == 2
    paper.end_of_day(db, MON)
    paper.end_of_day(db, date(2026, 12, 15))
    db.refresh(f3)
    assert f3.status == "EXPIRED"
    assert db.query(PaperPlan).filter(PaperPlan.external_file_id == f3.id).one().status == "EXPIRED"


def test_ledger_reconcile_sync_and_outcomes(env):
    from app import ledger, paper
    db, oa = env, FakeOA()
    paper.load_watchlist(db, MON)
    tick(db, oa, MON, 9, 15, AAA=99, BBB=200.5)
    tick(db, oa, MON, 10, 0, AAA=94.9, BBB=204.5)
    out = ledger.day_end(db, oa, MON)
    s = out["ledger"]
    assert out["sync"]["paper_fills"] == 4 and out["sync"]["tagged"] >= 2
    for name in ("ledger.csv", "events.csv", "reconcile.csv", "ledger.md"):
        assert os.path.exists(os.path.join(s["folder"], name))
    assert s["check"] == [] and s["entries"] == 2 and s["t1_hits"] == 1
    # paper trades are tagged with the plan's strategy; live data untouched
    names = {st.name for st in db.query(Strategy).all()}
    assert {"WL-top15-breakeven", "WL-fresh-trail"} <= names
    assert db.query(JournalTrade).filter(JournalTrade.account == "paper").count() == 2
    assert db.query(JournalTrade).filter(JournalTrade.account == "live").count() == 0
    # the day is closed once, even if day_end runs again
    b = db.get(PaperPlan, f"WL:{RUN}:BBB:fresh")
    assert b.sessions_held == 1
    ledger.day_end(db, oa, MON)
    assert b.sessions_held == 1
    # a quantity mismatch is flagged
    b.open_qty += 1
    db.commit()
    assert "BBB" in ledger.write_ledger(db, oa, MON)["check"]
    b.open_qty -= 1
    db.commit()
    with open(os.path.join(settings.ledger_dir, "paper_outcomes.csv")) as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 1 and rows[0]["symbol"] == "AAA" and rows[0]["first_hit"] == "sl"
    assert rows[0]["source"] == "paper" and rows[0]["hit_t1"] == "False" and float(rows[0]["R_net"]) < 0
    assert set(ledger.OUTCOME_COLS) == set(rows[0])
    # reports render
    from app import reports
    assert "Paper trading" in reports.paper_daily_report(db, s, MON)
    assert "Paper trading week" in reports.paper_weekly_report(db, MON)
    # API views
    from app.routes import paper as api
    summ = api.summary(db)
    assert summ["overall"]["filled"] == 1 and summ["counts"]["T1_DONE"] == 1
    assert {r["name"] for r in summ["by_strategy"]} == {"WL-top15-breakeven"}
    active = api.plans(status="active", kind=None, db=db)
    assert [p["symbol"] for p in active] == ["BBB"] and active[0]["shadow_R"]["trail"] is None
    assert any(e["kind"] == "T1" for e in api.events(f"WL:{RUN}:BBB:fresh", db))


def test_market_minutes():
    from app.paper import market_minutes
    assert market_minutes(at(MON, 9, 15), at(MON, 10, 15)) == 60
    assert market_minutes(at(date(2026, 12, 11), 15, 0), at(MON, 9, 45)) == 60   # Fri 30 + Mon 30
