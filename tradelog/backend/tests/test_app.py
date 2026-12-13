"""Run: cd backend && DATABASE_URL=sqlite:///./test.db pytest -q"""
import os
from datetime import datetime

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"
os.environ["APP_PASSWORD"] = "pw"
os.environ["UPLOAD_DIR"] = "./test_uploads"
os.environ["IMPORT_DIR"] = "./test_imports"
if os.path.exists("./test.db"):
    os.remove("./test.db")

from fastapi.testclient import TestClient  # noqa: E402

from app.matcher import FillIn, build_round_trips  # noqa: E402


def F(uid, sym, side, qty, price, t, exch="NSE", product="MIS"):
    return FillIn(uid=uid, trade_id=uid, exchange=exch, tradingsymbol=sym, product=product,
                  transaction_type=side, quantity=qty, price=price,
                  fill_time=datetime.fromisoformat(f"2026-12-08T{t}"))


def test_partial_exits_and_flip():
    fills = [
        F("1", "INFY", "BUY", 100, 1500, "09:20:00"),
        F("2", "INFY", "SELL", 50, 1510, "10:00:00"),
        F("3", "INFY", "SELL", 75, 1520, "11:00:00"),  # closes 50, flips short 25
        F("4", "INFY", "BUY", 25, 1515, "12:00:00"),
    ]
    trips = build_round_trips(fills)
    assert len(trips) == 2
    long_, short = sorted(trips, key=lambda t: t.entry_time)
    assert long_.status == "CLOSED" and long_.direction == "LONG"
    assert round(long_.realised, 2) == 50 * 10 + 50 * 20
    assert short.direction == "SHORT" and short.status == "CLOSED"
    assert round(short.realised, 2) == 25 * 5


def test_cnc_sell_without_history_is_unmatched_and_fno_short_ok():
    trips = build_round_trips([
        F("a", "TCS", "SELL", 10, 4000, "09:30:00", product="CNC"),
        F("b", "NIFTY26DEC24000CE", "SELL", 75, 120, "09:30:00", exch="NFO", product="NRML"),
        F("c", "NIFTY26DEC24000CE", "BUY", 75, 100, "14:00:00", exch="NFO", product="NRML"),
    ])
    st = {t.tradingsymbol: t for t in trips}
    assert st["TCS"].status == "UNMATCHED"
    assert st["NIFTY26DEC24000CE"].direction == "SHORT"
    assert round(st["NIFTY26DEC24000CE"].realised, 2) == 75 * 20


class FakeKite:
    def orders(self):
        return [{"order_id": "o1", "tradingsymbol": "INFY", "exchange": "NSE", "product": "MIS",
                 "transaction_type": "BUY", "quantity": 10, "status": "COMPLETE",
                 "order_timestamp": datetime(2026, 12, 9, 9, 20)}]

    def trades(self):
        return [
            {"trade_id": "t1", "order_id": "o1", "exchange": "NSE", "tradingsymbol": "INFY", "product": "MIS",
             "transaction_type": "BUY", "quantity": 10, "average_price": 1500.0,
             "fill_timestamp": datetime(2026, 12, 9, 9, 20)},
            {"trade_id": "t2", "order_id": "o2", "exchange": "NSE", "tradingsymbol": "INFY", "product": "MIS",
             "transaction_type": "SELL", "quantity": 10, "average_price": 1490.0,
             "fill_timestamp": datetime(2026, 12, 9, 10, 5)},
        ]

    def positions(self):
        return {"net": [{"exchange": "NSE", "tradingsymbol": "INFY", "product": "MIS", "quantity": 0,
                         "average_price": 0, "last_price": 1491, "pnl": -100, "m2m": -100}]}

    def holdings(self):
        return [{"exchange": "NSE", "tradingsymbol": "HDFCBANK", "isin": "INE040A01034", "quantity": 5,
                 "t1_quantity": 0, "average_price": 1600, "last_price": 1700, "close_price": 1690,
                 "pnl": 500, "day_change_percentage": 0.6}]

    def margins(self):
        return {"equity": {"net": 100000, "available": {"cash": 90000}, "utilised": {"debits": 10000}}}


def test_api_flow(monkeypatch):
    from app import kite_service
    from app.main import app
    monkeypatch.setattr(kite_service, "get_client", lambda db: FakeKite())

    with TestClient(app) as c:
        assert c.get("/api/trades").status_code == 401
        tok = c.post("/api/auth/login", json={"password": "pw"}).json()["token"]
        h = {"Authorization": f"Bearer {tok}"}

        r = c.post("/api/sync", headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["journal_trades"] == 1

        csv = ("symbol,isin,trade_date,exchange,segment,series,trade_type,auction,quantity,price,trade_id,order_id,order_execution_time\n"
               "SBIN,X,2026-12-01,NSE,EQ,EQ,buy,false,20,800,c1,oc1,2026-12-01T09:30:00\n"
               "SBIN,X,2026-12-01,NSE,EQ,EQ,sell,false,20,812.5,c2,oc2,2026-12-03T14:00:00\n")
        r = c.post("/api/import/tradebook", headers=h, files={"file": ("tb.csv", csv, "text/csv")})
        assert r.json()["inserted"] == 2, r.text

        trades = c.get("/api/trades", headers=h).json()
        assert len(trades) == 2
        infy = next(t for t in trades if t["tradingsymbol"] == "INFY")
        sbin = next(t for t in trades if t["tradingsymbol"] == "SBIN")
        assert infy["gross_pnl"] == -100 and infy["holding"] == "INTRADAY"
        assert sbin["gross_pnl"] == 250 and sbin["holding"] == "POSITIONAL"

        strat = c.get("/api/strategies", headers=h).json()[0]
        mistake = next(t for t in c.get("/api/tags", headers=h).json() if t["kind"] == "MISTAKE")
        from urllib.parse import quote
        r = c.put(f"/api/trades/{quote(infy['key'], safe='')}/review", headers=h, json={
            "strategy_id": strat["id"], "emotion": "FOMO", "stop_loss": 1490, "charges": 20,
            "tag_ids": [mistake["id"]], "followed_plan": False})
        assert r.status_code == 200, r.text

        # re-sync must keep the review
        c.post("/api/sync", headers=h)
        infy = next(t for t in c.get("/api/trades", headers=h).json() if t["tradingsymbol"] == "INFY")
        assert infy["net_pnl"] == -120 and infy["r_multiple"] == -1.2 and infy["tags"]

        d = c.get("/api/dashboard", headers=h).json()
        assert d["kpis"]["trades"] == 2 and d["kpis"]["net_pnl"] == 130
        assert any(m["name"] == mistake["name"] for m in d["by_mistake"])

        st = {r["name"]: r for r in d["strategy_table"]}
        assert set(st) == {strat["name"], "Untagged"}
        s = st[strat["name"]]
        assert s["trades"] == 1 and s["net_pnl"] == -120 and s["win_rate"] == 0
        assert s["avg_r"] == -1.2 and s["max_drawdown"] == -120 and s["plan_followed_pct"] == 0
        assert s["recent"]["trades"] == 1 and d["recent_from"] == "2026-11-10"
        assert st["Untagged"]["net_pnl"] == 250 and st["Untagged"]["profit_factor"] is None
        assert d["strategy_table"][0]["name"] == "Untagged"  # sorted by net P&L
        assert d["strategy_curves"] == [
            {"date": "2026-12-03", strat["name"]: 0.0, "Untagged": 250.0},
            {"date": "2026-12-09", strat["name"]: -120.0, "Untagged": 250.0},
        ]
        one = c.get(f"/api/dashboard?strategy_id={strat['id']}", headers=h).json()
        assert [r["name"] for r in one["strategy_table"]] == [strat["name"]]

        # Telegram reports (built from the same data)
        from datetime import date
        from app import reports
        from app.db import SessionLocal
        with SessionLocal() as db:
            daily = reports.daily_report(db, date(2026, 12, 9))
            week = reports.weekly_report(db, date(2026, 12, 11))  # Friday; SBIN closed last week
        assert "INFY" in daily and "-₹120" in daily and "Win rate 0.0%" in daily
        assert "Weekly summary (real trades) · 07 Dec" in week and "Win rate <b>0.0%</b>" in week
        assert "last week +₹250, 100.0%" in week
        assert f"Best: <b>{strat['name']}</b>" in week and mistake["name"] in week
        assert c.post("/api/telegram/test", headers=h).status_code == 409  # no token configured

        assert c.put("/api/daily-reviews/2026-12-09", headers=h,
                     json={"lessons": "Wait for confirmation", "rules_score": 6}).status_code == 200
        day = c.get("/api/daily-reviews/2026-12-09", headers=h).json()
        assert day["review"]["lessons"] and day["kpis"]["trades"] == 1

        p = c.get("/api/portfolio", headers=h).json()
        assert p["totals"]["pnl"] == 500 and p["funds"]["net"] == 100000


def test_telegram_token_parsing_and_chat_gate(monkeypatch):
    from app import kite_service, telegram_bot
    from app.config import settings

    url = "http://localhost:8080/api/kite/callback?action=login&type=login&status=success&request_token=AbC123xyz456DEF789ghi0"
    assert telegram_bot.extract_request_token(url) == "AbC123xyz456DEF789ghi0"
    assert telegram_bot.extract_request_token("  AbC123xyz456DEF789ghi0 ") == "AbC123xyz456DEF789ghi0"
    assert telegram_bot.extract_request_token("hello there") is None

    sent = []
    monkeypatch.setattr(telegram_bot, "send", lambda text, chat_id=None: sent.append((chat_id, text)) or True)
    monkeypatch.setattr(settings, "telegram_bot_token", "x")

    # no chat id configured: /start reveals the sender's id, nothing else works
    monkeypatch.setattr(settings, "telegram_chat_id", "")
    telegram_bot.handle_update({"update_id": 1, "message": {"chat": {"id": 42}, "text": "/start"}})
    telegram_bot.handle_update({"update_id": 2, "message": {"chat": {"id": 42}, "text": "/login"}})
    assert len(sent) == 1 and sent[0][0] == "42" and "<code>42</code>" in sent[0][1]

    # strangers are ignored; the owner can paste the redirect URL to log in
    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    sent.clear()
    telegram_bot.handle_update({"update_id": 3, "message": {"chat": {"id": 7}, "text": "/status"}})
    assert sent == []

    class S:
        user_id = "AB1234"
    got = {}
    monkeypatch.setattr(kite_service, "complete_login", lambda db, tok: got.setdefault("tok", tok) and S())
    monkeypatch.setattr(telegram_bot, "_sync_text", lambda db: "Synced: fills 3")
    telegram_bot.handle_update({"update_id": 4, "message": {"chat": {"id": 42}, "text": url}})
    assert got["tok"] == "AbC123xyz456DEF789ghi0"
    assert "Kite connected as AB1234" in sent[-1][1] and "Synced" in sent[-1][1]

    def boom(db, tok):
        raise RuntimeError("token expired")
    monkeypatch.setattr(kite_service, "complete_login", boom)
    telegram_bot.handle_update({"update_id": 5, "message": {"chat": {"id": 42}, "text": url}})
    assert "login failed" in sent[-1][1]


def test_health_detail_and_heartbeat(tmp_path, monkeypatch):
    from app import scheduler
    from app.config import settings
    from app.main import app
    monkeypatch.setattr(settings, "state_dir", str(tmp_path))
    with TestClient(app) as c:
        d = c.get("/api/health/detail").json()
        assert d["ok"] is True and d["executor_heartbeat_age_s"] is None
        assert d["kite"] == {"connected": False} and d["plan_ready"] in (True, False)
        assert "paper_plans" in d
        scheduler.heartbeat({"plans": 0})
        assert c.get("/api/health/detail").json()["executor_heartbeat_age_s"] < 60
