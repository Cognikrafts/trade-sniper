"""Dividends tab: what a sent message recommended is saved once and frozen, then followed with dividends and splits."""
import json
import os
from datetime import datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from fastapi.testclient import TestClient  # noqa: E402

from app import dividend_tracker as dt, scheduler, telegram_bot  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models import DividendRecommendation as Rec, DividendShortlist as Short  # noqa: E402
from app.security import make_token  # noqa: E402


def pick(symbol, signal="ACCUMULATE", close=100.0, **kw):
    return {"symbol": symbol, "name": symbol, "industry": "IT", "signal": signal, "why": "ok", "score": 80.0, "close": close,
            "buy_below": 120.0, "yield_safe_pct": 4.0, "payout_3y_pct": 40.0, "months": [2, 8], "next_ex": "2027-02-10",
            "next_ex_announced": False, **kw}


def book(day, picks, due=True, track=None, bench=200.0, message="Picks M&M"):
    t = {p["symbol"]: {"close": p["close"], "actions": []} for p in picks}
    t["NIFTYBEES"] = {"close": bench, "actions": []}
    return {"date": day, "generated": f"{day}T08:00:00+05:30", "due": due, "message": message, "missing": [],
            "benchmark": "NIFTYBEES", "picks": picks, "basket": None, "track": {**t, **(track or {})}}


@pytest.fixture
def world(tmp_path, monkeypatch):
    Base.metadata.drop_all(engine, tables=[Rec.__table__, Short.__table__])
    Base.metadata.create_all(engine)
    (tmp_path / "dividend").mkdir()
    monkeypatch.setattr(settings, "watchlist_dir", str(tmp_path))
    monkeypatch.setattr(settings, "state_dir", str(tmp_path / "state"))
    sent, ok = [], [True]
    monkeypatch.setattr(telegram_bot, "send", lambda text: (sent.append(text) or True) if ok[0] else False)

    def day(data, now=None):
        (tmp_path / "dividend" / "recommendation.json").write_text(json.dumps(data), encoding="utf-8")
        monkeypatch.setattr(scheduler, "now_ist", lambda: datetime.fromisoformat(now or f"{data['date']}T09:00:00"))
        scheduler.dividend_watch()
    day.sent, day.ok = sent, ok
    return day


def rows():
    with SessionLocal() as db:
        return {r.key: r for r in db.query(Rec).all()}


def view():
    with SessionLocal() as db:
        return dt.overview(db)


def test_sent_once_and_only_the_accumulate_list_is_recommended(world):
    data = book("2026-12-28", [pick("A"), pick("B", "BUY ZONE")])
    world(data)
    world(data)
    assert world.sent == ["Picks M&amp;M"] and list(rows()) == ["A:2026-12-28"]          # escaped for Telegram's HTML
    assert len(view()["picks"]) == 2


def test_a_failed_send_recommends_nothing_and_is_retried(world):
    world.ok[0] = False
    data = book("2026-12-28", [pick("A")])
    world(data)
    assert rows() == {}
    world.ok[0] = True
    world(data, "2026-12-29T09:00:00")
    assert len(world.sent) == 1 and rows()["A:2026-12-28"].sent_at == datetime(2026, 12, 29, 9)


def test_no_message_when_not_due_or_too_old(world):
    world(book("2026-12-28", [pick("A")], due=False))
    world(book("2026-12-21", [pick("A")]), "2026-12-28T09:00:00")
    assert world.sent == [] and rows() == {}


def test_database_trouble_neither_stops_the_message_nor_loses_the_picks(world, monkeypatch):
    real = dt.save, dt.update

    def broken(*_):
        raise RuntimeError("db down")
    monkeypatch.setattr(dt, "save", broken)
    monkeypatch.setattr(dt, "update", broken)
    data = book("2026-12-28", [pick("A")])
    world(data)
    assert len(world.sent) == 1 and rows() == {}
    monkeypatch.setattr(dt, "save", real[0])
    monkeypatch.setattr(dt, "update", real[1])
    world(data)
    assert len(world.sent) == 1 and len(rows()) == 1


def test_return_counts_dividends_and_splits_against_the_index(world):
    world(book("2026-12-28", [pick("A")]))
    acts = [{"ex": "2026-12-28", "dividend": 9.0},                                      # ex on the price date: already gone
            {"ex": "2027-02-10", "dividend": 5.0}, {"ex": "2027-03-01", "factor": 0.5}, {"ex": "2027-03-01", "dividend": 2.0},
            {"ex": "2027-08-10", "dividend": 1.0}]
    later = book("2027-08-31", [pick("A", "WAIT", close=60.0)], due=False, bench=220.0,
                 track={"A": {"close": 60.0, "actions": acts}})
    world(later)
    world(later)                                                                        # a second round adds nothing
    i = view()["items"][0]
    assert (i["units"], i["dividends"]) == (2.0, 9.0)                                   # 5 + 2 on the old share, 1 on two new
    assert (i["price_pct"], i["income_pct"], i["total_pct"], i["bench_pct"]) == pytest.approx((20, 9, 29, 10))
    assert (i["price"], i["signal"], i["yield_pct"]) == (100.0, "WAIT", 4.0)            # the recommendation stays as sent
    s = view()["stats"]
    assert (s["measured"], s["ahead_rate"], s["review"], s["since"]) == (1, 1.0, 0, "2026-12-28")


def test_missing_amount_demerger_and_no_trade_are_said(world):
    world(book("2026-12-28", [pick("A"), pick("B"), pick("C")]))
    later = book("2027-03-31", [], due=False, track={
        "A": {"close": 90.0, "actions": [{"ex": "2027-02-01", "dividend": None}], "off": None},
        "B": {"close": 50.0, "actions": [{"ex": "2027-02-01", "event": "demerger"}], "off": "yield is now 1.0%, under the 2% screen"}})
    world(later)
    r = {k[0]: v for k, v in rows().items()}
    assert "no amount" in r["A"].check and r["A"].signal == "ACCUMULATE"                  # no data today: keep the last signal
    assert "Demerger" in r["B"].check and r["B"].signal == "OFF LIST"
    assert r["C"].last_date.isoformat() == "2026-12-28" and r["C"].last_price == 100.0


def test_next_message_reports_results_and_picks_that_now_fail(world):
    world(book("2026-12-28", [pick("A"), pick("B"), pick("C")]))
    world(book("2027-01-04", [pick("A", close=110.0), pick("B", "REJECT", close=80.0, why="pays out 120% of profit")],
               track={"C": {"close": 100.0, "actions": [], "off": "dividend missed: 0 unbroken years left"}}))
    text = world.sent[1]
    assert "3 earlier picks since 28 Dec 2026, median +0.0%" in text and "Nifty 50 +0.0%" in text
    assert "• B: pays out 120% of profit" in text and "• C: dividend missed" in text and "• A" not in text
    assert view()["stats"]["review"] == 2


def test_a_stock_is_recommended_again_only_after_a_long_absence(world):
    world(book("2026-12-28", [pick("A")]))
    world(book("2027-01-29", [pick("A", "NEAR")]))
    world(book("2027-02-26", [pick("A")]))                                              # back within 90 days: same row
    assert len(rows()) == 1
    world(book("2027-03-31", [pick("A", "WAIT")]))
    world(book("2027-07-30", [pick("A", close=70.0)]))
    assert set(rows()) == {"A:2026-12-28", "A:2027-07-30"} and rows()["A:2027-07-30"].price == 70.0


def test_an_older_file_does_not_turn_the_clock_back(world):
    world(book("2026-12-28", [pick("A")]))
    world(book("2026-12-24", [pick("A", "REJECT", close=1.0)], due=False))
    assert rows()["A:2026-12-28"].last_price == 100.0 and rows()["A:2026-12-28"].signal == "ACCUMULATE"


def test_api_needs_login(world):
    client = TestClient(app)
    assert client.get("/api/dividends").status_code == 401
    r = client.get("/api/dividends", headers={"Authorization": f"Bearer {make_token()}"})
    assert r.status_code == 200 and r.json()["items"] == [] and r.json()["stats"]["median_total"] is None


def test_the_price_plan_is_saved_and_its_parts_followed(world):
    plan = lambda *reached, start="2026-12-28": {"start": start, "asof": reached[-1], "prices": [110, 95, 80],
                                                 "reached": [*reached, None, None, None][:3]}
    world(book("2026-12-28", [pick("A", plan=plan("2026-12-28"))]))
    world(book("2027-01-29", [pick("A", "BUY ZONE", 94.0, plan=plan("2026-12-28", "2027-01-29"))]))
    assert rows()["A:2026-12-28"].details["plan"]["reached"] == ["2026-12-28", "2027-01-29", None]
    world(book("2027-12-29", [pick("A", plan=plan("2027-12-29", start="2027-12-29"))]))       # next year's plan is another one
    assert rows()["A:2026-12-28"].details["plan"]["start"] == "2026-12-28"


def test_both_buy_lists_are_followed_and_remembered(world):
    world(book("2026-12-28", [pick("A"), pick("S", "STRONG"), pick("B", "BUY ZONE")]))
    world(book("2026-12-29", [pick("A"), pick("S"), pick("B", "BUY ZONE")], due=False))       # S came near its low: still one pick
    r = rows()
    assert set(r) == {"A:2026-12-28", "S:2026-12-28"}
    assert r["S:2026-12-28"].signal == "ACCUMULATE" and r["S:2026-12-28"].details["list"] == "STRONG"


def stays():
    with SessionLocal() as db:
        return {r.key: r for r in db.query(Short).all()}


def test_shortlist_is_followed_from_the_day_a_stock_joins(world):
    core, res = {"shortlist": "core", "priority": 88.0}, {"shortlist": "reserve", "priority": 80.0}
    world(book("2026-12-28", [pick("A", **core), pick("W", "STRONG")]))
    joined = book("2027-01-29", [pick("A", close=110.0, **core), pick("W", "STRONG", close=50.0, **res)], due=False, bench=210.0)
    world(joined)                                                                       # no message needed
    world(joined)
    r = stays()
    assert set(r) == {"A:2026-12-28", "W:2027-01-29"} and (r["W:2027-01-29"].price, r["W:2027-01-29"].kind) == (50.0, "reserve")
    world(book("2027-02-26", [pick("A", close=120.0, shortlist_why="pays out 91% of profit"), pick("W", "STRONG", close=55.0, **core)], due=False,
               bench=210.0, track={"W": {"close": 55.0, "actions": [{"ex": "2027-01-15", "dividend": 9.0}, {"ex": "2027-02-10", "dividend": 1.0}]}}))
    v = view()
    s = {x["symbol"]: x for x in v["shortlist"]}
    assert (s["A"]["left_date"], s["A"]["left_why"], s["W"]["left_date"], s["W"]["kind"]) == ("2027-02-26", "pays out 91% of profit", None, "core")
    assert (s["W"]["total_pct"], s["W"]["bench_pct"]) == pytest.approx((12, 0))           # the dividend before it joined does not count
    assert [x["symbol"] for x in v["shortlist"]] == ["W", "A"]                          # those still on it first
    assert (v["compare"]["shortlist"]["count"], v["compare"]["others"]["count"]) == (2, 1)      # W was sent before it was shortlisted
    assert v["compare"]["shortlist"]["median_ahead"] == pytest.approx((12 + 15) / 2)
    world(book("2027-03-31", [pick("A", close=130.0)], due=False))
    assert stays()["A:2026-12-28"].last_price == 130.0                                  # followed after it left
    assert stays()["W:2027-01-29"].left_date is None                                    # no data today is not an exit


def test_a_short_absence_is_the_same_stay_and_a_long_one_is_not(world):
    on = {"shortlist": "core", "priority": 88.0}
    world(book("2026-12-28", [pick("A", **on)], due=False))
    world(book("2026-12-29", [pick("A", priority=74.0)], due=False))
    assert stays()["A:2026-12-28"].left_why == "priority fell to 74"
    world(book("2026-12-30", [pick("A", **on)], due=False))
    assert list(stays()) == ["A:2026-12-28"] and stays()["A:2026-12-28"].left_date is None
    world(book("2027-01-04", [pick("A", "REJECT", why="pays out 120%")], due=False))
    assert stays()["A:2026-12-28"].left_why == "now REJECT: pays out 120%"
    world(book("2027-06-30", [pick("A", close=70.0, **on)], due=False))
    assert set(stays()) == {"A:2026-12-28", "A:2027-06-30"} and stays()["A:2027-06-30"].price == 70.0


def test_shortlist_ignores_an_older_file_and_takes_a_corrected_one(world):
    on = {"shortlist": "core", "priority": 88.0}
    world(book("2026-12-28", [pick("A", **on), pick("B", **on)], due=False))
    world(book("2026-12-24", [pick("A"), pick("C", **on)], due=False))
    assert set(stays()) == {"A:2026-12-28", "B:2026-12-28"} and stays()["A:2026-12-28"].left_date is None
    world(book("2026-12-28", [pick("A", **on), pick("B")], due=False))                    # the same day made again without B
    assert set(stays()) == {"A:2026-12-28"}
