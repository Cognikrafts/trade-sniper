"""IPO tab: a recommendation is saved once and frozen, then gets its listing result."""
import json
import os
from datetime import datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app import ipo_tracker, scheduler, telegram_bot  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import IpoRecommendation  # noqa: E402
from app.security import make_token  # noqa: E402

NOW = datetime(2026, 12, 30, 14, 20)


def ipo(id_, name, verdict, type_="IPO", **kw):
    return {"id": id_, "name": name, "type": type_, "verdict": verdict, "open": "2026-12-28", "close": "2026-12-30",
            "listing": "2027-01-04", "price": 100.0, "lot": 100.0, "gmp_pct": 30.0, "gmp_rs": 30.0, "qib": 50.0,
            "nii": 9.0, "retail": 5.0, "total_sub": 20.0, "qib_signal": "strong", "quality": ["Strong", 5, 5],
            "notes": [], "details": {"roe": 20.0}, **kw}


@pytest.fixture
def world(tmp_path, monkeypatch):
    Base.metadata.drop_all(engine, tables=[IpoRecommendation.__table__])
    Base.metadata.create_all(engine)
    (tmp_path / "ipo").mkdir()
    monkeypatch.setattr(settings, "watchlist_dir", str(tmp_path))
    monkeypatch.setattr(settings, "state_dir", str(tmp_path / "state"))
    monkeypatch.setattr(scheduler, "now_ist", lambda: NOW)

    def write(name, body):
        (tmp_path / "ipo" / name).write_text(json.dumps(body), encoding="utf-8")
    write("recommendation.json", {
        "generated": "2026-12-30T14:17:00+05:30", "problems": [],
        "ipos": [ipo(1, "Good", "APPLY"), ipo(2, "Small", "APPLY", "SME"), ipo(3, "Flat", "SKIP", gmp_pct=1.0),
                 ipo(4, "Later", "APPLY", close="2026-12-31")],
        "evidence": {"verdict": {"APPLY": {"n": 90, "up": 81, "median": 30.0, "worst": -5.0}},
                     "qib": {"IPO|strong": {"n": 50, "up": 45, "median": 22.0, "worst": -9.0}}}})
    return write


def rows():
    with SessionLocal() as db:
        return {r.name: r for r in db.query(IpoRecommendation).all()}


def overview():
    with SessionLocal() as db:
        return ipo_tracker.overview(db, NOW.date())


def test_failed_send_is_not_a_recommendation_and_retry_makes_no_duplicate(world, monkeypatch):
    answers = [False, True]
    monkeypatch.setattr(telegram_bot, "send", lambda text: answers.pop(0))
    scheduler.ipo_watch()
    assert set(rows()) == {"Good", "Small", "Flat"} and overview()["items"] == []
    scheduler.ipo_watch()
    assert len(overview()["items"]) == 3 and rows()["Good"].sent_at == NOW and rows()["Good"].final_figures


def test_sent_figures_are_frozen(world):
    with SessionLocal() as db:
        ipo_tracker.save(db, [ipo(1, "Good", "APPLY")], True, NOW, sent=True)
        ipo_tracker.save(db, [ipo(1, "Good", "SKIP", gmp_pct=0.0)], True, NOW, sent=True)
    assert (rows()["Good"].verdict, rows()["Good"].gmp_pct) == ("APPLY", 30.0)


def test_database_error_does_not_stop_the_message(world, monkeypatch):
    sent = []

    def broken(*_, **__):
        raise RuntimeError("db down")
    monkeypatch.setattr(ipo_tracker, "save", broken)
    monkeypatch.setattr(telegram_bot, "send", lambda text: sent.append(text) or True)
    scheduler.ipo_watch()
    assert len(sent) == 1


def test_listing_results_and_statistics(world, monkeypatch):
    monkeypatch.setattr(telegram_bot, "send", lambda text: True)
    scheduler.ipo_watch()
    assert {i["status"] for i in overview()["items"]} == {"WAITING"}
    scheduler.ipo_results()                                                      # no listings.json yet
    world("listings.json", {"rows": {
        "1": {"name": "Good", "close": "2026-12-30", "listed": "2027-01-05", "listing_price": 120.0, "day_close": 110.0,
              "symbol": "GOOD", "exchange": "NSE", "source": "NSE bhavcopy"},
        "2": {"name": "Small", "close": "2026-12-30", "listed": "2027-01-04", "listing_price": 90.0,
              "source": "InvestorGain"},
        "3": {"name": "Flat", "close": "2026-12-30", "listed": "2027-01-04"}}})
    scheduler.ipo_results()
    o = overview()
    by = {i["name"]: i for i in o["items"]}
    assert (by["Good"]["listing_gain_pct"], by["Good"]["min_gain"], by["Good"]["listing_date"]) == (20.0, 2000, "2027-01-05")
    assert (by["Small"]["min_gain"], by["Small"]["min_amount"], by["Flat"]["status"]) == (-2000, 20000, "WAITING")
    s = o["overall"]
    assert (s["count"], s["listed"], s["up_rate"], s["median_gain"], s["gmp_miss"]) == (2, 2, 0.5, 5.0, 25.0)
    assert o["by_verdict"][0]["past_up_rate"] == 0.9
    assert [g["name"] for g in o["by_qib"]] == ["Mainboard, QIB strong", "SME, QIB strong"]
    with SessionLocal() as db:
        flat = db.get(IpoRecommendation, "IG:3")
        assert ipo_tracker.status(flat, datetime(2027, 1, 20).date()) == "NOT_FOUND"


def test_open_ipos_show_before_anything_is_sent(world):
    o = overview()
    assert o["items"] == [] and rows() == {}                                     # shown, not saved
    assert [i["name"] for i in o["open"]["items"]] == ["Good", "Small", "Flat", "Later"]
    assert o["open"]["items"][0]["verdict"] == "APPLY" and o["open"]["updated"].startswith("2026-12-30T14:17")
    with SessionLocal() as db:
        later = ipo_tracker.overview(db, datetime(2026, 12, 31).date())
        assert [i["name"] for i in later["open"]["items"]] == ["Later"]          # closed ones drop out


def test_api_needs_login(world):
    client = TestClient(app)
    assert client.get("/api/ipo/recommendations").status_code == 401
    r = client.get("/api/ipo/recommendations", headers={"Authorization": f"Bearer {make_token()}"})
    assert r.status_code == 200 and r.json()["items"] == []
