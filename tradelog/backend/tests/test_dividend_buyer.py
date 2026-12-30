"""Dividend buyer: the money, which stock and how much, practice results, and real orders against a stand-in for Kite."""
import json
import os
from datetime import date, datetime

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite:///./test.db")
os.environ["ENABLE_SCHEDULER"] = "false"

from kiteconnect import exceptions as kx  # noqa: E402

from app import accumulator as ac, kite_service, sync  # noqa: E402
from app.config import settings  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.models import AccumCash, AccumOrder, AccumState, Fill, JournalTrade, Order, SyncLog  # noqa: E402

C = ac.config()
TABLES = [t.__table__ for t in (AccumCash, AccumOrder, AccumState, Order, SyncLog, Fill, JournalTrade)]
HOLIDAY = "26-Jan-2026"


def pick(sym, close=500.0, prices=(600.0, 520.0, 450.0), priority=80.0, signal="STRONG", kind="core", industry=None, reached=1, **kw):
    return {"symbol": sym, "signal": signal, "shortlist": kind, "priority": priority, "close": close, "industry": industry or sym, "why": "ok",
            "plan": {"start": "2025-12-24", "asof": "2026-01-05", "prices": list(prices), "reached": ["x"] * reached + [None] * (3 - reached)}, **kw}


class Kite:
    """Accepts orders and fills them when told to."""

    def __init__(self):
        self.book, self.net, self.fail, self.sent, self.cancelled = [], 1e6, None, [], []

    def margins(self, segment=None):
        return {"net": self.net} if segment else {"equity": {"net": self.net}}

    def place_order(self, **o):
        self.sent.append(o)
        if self.fail and not getattr(self.fail, "arrived", False):
            raise self.fail
        self.book.append({"order_id": f"K{len(self.book) + 1}", "status": "OPEN", "filled_quantity": 0, "average_price": 0, "status_message": None,
                          "order_timestamp": datetime(2026, 1, 6, 9, 45), **o})
        if self.fail:
            raise self.fail
        return self.book[-1]["order_id"]

    def fill(self, qty=None, price=None):
        o = self.book[-1]
        o.update(filled_quantity=qty or o["quantity"], average_price=price or o["price"], status="OPEN" if qty else "COMPLETE")

    def orders(self):
        return self.book

    def cancel_order(self, variety, order_id, **_):
        self.cancelled.append(order_id)
        next(o for o in self.book if o["order_id"] == order_id)["status"] = "CANCELLED"

    def trades(self):
        return [{"trade_id": f"T{o['order_id']}", "order_id": o["order_id"], "exchange": "NSE", "tradingsymbol": o["tradingsymbol"], "product": "CNC",
                 "transaction_type": "BUY", "quantity": o["filled_quantity"], "average_price": o["average_price"], "fill_timestamp": datetime(2026, 1, 6, 9, 46)}
                for o in self.book if o["filled_quantity"]]

    def positions(self):
        return {"net": []}

    def holdings(self):
        return []

    def get_virtual_contract_note(self, params):
        return [{"charges": {"total": 1.5}}]


class World:
    def __init__(self, folder, monkeypatch):
        self.file, self.kite, self.mp = folder / "dividend" / "recommendation.json", Kite(), monkeypatch
        self.file.parent.mkdir()
        (folder / "reference" / "holidays").mkdir(parents=True)
        (folder / "reference" / "holidays" / "NSE_2026.csv").write_text(f"Sr. No,Date,Day,Description\n1,{HOLIDAY},Monday,Republic Day\n")
        monkeypatch.setattr(settings, "watchlist_dir", str(folder))
        monkeypatch.setattr(settings, "accumulate_live", False)
        monkeypatch.setattr(kite_service, "get_client", lambda db: self.kite)
        self.db = SessionLocal()

    def live(self):
        self.mp.setattr(settings, "accumulate_live", True)
        return self

    def list(self, day, *picks, track=None):
        t = {p["symbol"]: {"close": p["close"], "low": p["close"], "high": p["close"], "actions": []} for p in picks}
        self.file.write_text(json.dumps({"date": day, "generated": f"{day}T08:00:00", "picks": list(picks), "track": {**t, **(track or {})}}))

    def run(self, when):
        ac.tick(self.db, datetime.fromisoformat(when if "T" in when else f"{when}T09:45:00"))

    def money(self, amount, pot="daily", day="2025-12-01", m=None):
        self.db.add(AccumCash(mode=m or ac.mode(), day=date.fromisoformat(day), kind="move", pot=pot, amount=amount))
        self.db.commit()

    def orders(self):
        return [(o.symbol, o.qty, o.limit_price, o.pot, o.status) for o in ac.orders(self.db, ac.mode())]

    def pot(self, pot="daily"):
        return round(ac.balance(self.db, ac.mode(), pot, C), 2)

    def blocked(self):
        return ac.get_state(self.db, "blocked")["reason"]


@pytest.fixture
def w(tmp_path, monkeypatch):
    Base.metadata.drop_all(engine, tables=TABLES)
    Base.metadata.create_all(engine)
    world = World(tmp_path, monkeypatch)
    yield world
    world.db.close()


# ---------------------------------------------------------------- money
def day_run(w, d, hour="09:45"):
    prev = ac.previous_trading_day(date.fromisoformat(d))
    w.list(prev.isoformat())
    w.run(f"{d}T{hour}:00")


def test_added_money_is_spread_over_the_trading_days_left(w):
    w.live().kite.net = 1e6
    assert "₹15,000 added: ₹10,500 for daily buying, ₹4,500 to the dip fund." in ac.add_money(w.db, 15000, datetime(2026, 1, 1, 9))
    days = ac.month_days(date(2026, 1, 1))
    assert len(days) == 21 and date(2026, 1, 26) not in days                             # the holiday is left out
    for n, d in enumerate(days, 1):
        day_run(w, d.isoformat())
        day_run(w, d.isoformat())                                                       # twice a day adds nothing
        assert w.pot() == 500 * n and w.pot("wait") == 10500 - 500 * n
    day_run(w, "2026-02-02")
    assert w.pot() == 10500 and w.pot("wait") == 0 and w.pot("dip") == 4500              # nothing new until money is added


def test_the_daily_amount_is_worked_out_again_every_day(w):
    w.live().kite.net = 1e6
    ac.add_money(w.db, 15000, datetime(2026, 1, 1, 9))
    day_run(w, "2026-01-01")
    p = ac.plan(w.db, "live", datetime(2026, 1, 1, 11), C)
    assert (p["first"], p["days"], p["daily"]) == (date(2026, 1, 2), 20, 500)
    text = ac.add_money(w.db, 10000, datetime(2026, 1, 1, 11))                           # more money: from the next day on
    assert "₹850 goes to the pot on each of 20 trading days, 02 Jan to 30 Jan." in text and "max_month" not in text
    day_run(w, "2026-01-12")                                                            # the VM was off for a week: the rest is spread again
    assert w.pot() == 500 + int(17000 / 14) and w.pot("dip") == 7500
    text = ac.add_money(w.db, -5000, datetime(2026, 1, 12, 11))
    assert "₹5,000 taken out" in text and w.pot("dip") == 6000 and w.pot("wait") == 17000 - int(17000 / 14) - 3500
    assert "At most ₹25,000 is bought in a month" in ac.add_money(w.db, 6000, datetime(2026, 1, 12, 12))
    day_run(w, "2026-01-30")                                                            # the last day gives all of it
    assert w.pot("wait") == 0


def test_money_added_late_in_a_month_lasts_through_the_next(w):
    w.live().kite.net = 1e6
    ac.add_money(w.db, 15000, datetime(2026, 1, 28, 11))
    p = ac.plan(w.db, "live", datetime(2026, 1, 28, 11), C)
    assert (p["first"], p["until"], p["days"]) == (date(2026, 1, 28), date(2026, 2, 27), 3 + 20) and p["daily"] == int(10500 / 23)
    evening = ac.plan(w.db, "live", datetime(2026, 1, 30, 16), C)                         # after the window and before a weekend
    assert evening["first"] == date(2026, 2, 2)


def test_practice_uses_the_monthly_plan_as_pretend_money(w):
    day_run(w, "2026-01-19")
    n = sum(d >= date(2026, 1, 19) for d in ac.month_days(date(2026, 1, 1)))
    assert w.pot() == int(10500 / n) and w.pot("dip") == 4500
    day_run(w, "2026-01-20")
    assert ac.added(w.db, "practice", date(2026, 1, 1)) == 15000
    day_run(w, "2026-01-31")                                                            # Saturday
    assert w.pot() == 2 * int(10500 / n)
    day_run(w, "2026-02-02")
    assert ac.added(w.db, "practice", date(2026, 2, 1)) == 15000


def test_no_money_added_means_no_buying_and_one_reminder_a_month(w):
    sent, send = sender()
    w.live()
    for d in ("2026-01-05", "2026-01-06"):
        day_run(w, d)
        ac.day_message(w.db, datetime.fromisoformat(f"{d}T15:35"), send)
    assert w.pot() == 0 and len(sent) == 1 and "send /addmoney 15000" in sent[0]
    ac.add_money(w.db, 15000, datetime(2026, 1, 6, 16))
    day_run(w, "2026-01-07")
    assert not ac.day_message(w.db, datetime(2026, 1, 7, 15, 35), send) and "a day until 30 Jan" in ac.status_message(w.db, datetime(2026, 1, 7, 16))


def test_real_buying_starts_from_zero_in_january_2027(w):
    folder = w.file.parent.parent / "reference" / "holidays"
    (folder / "NSE_holidays_2027.csv").write_text("Sr. No,Date,Day,Description,type\n1,26-Jan-27,Tuesday,Republic Day,\n")       # two-digit year
    w.money(1500)                                                                       # practice money of the week before
    w.live().kite.net = 15000
    assert "₹552 goes to the pot on each of 19 trading days, 04 Jan to 29 Jan." in ac.add_money(w.db, 15000, datetime(2027, 1, 4, 9))
    w.list("2027-01-01", pick("A"))
    w.run("2027-01-04")
    assert w.pot() == 552 and w.orders() == [] and w.blocked() is None                   # saving up
    w.list("2027-01-04", pick("A"))
    w.run("2027-01-05")
    assert [o["quantity"] for o in w.kite.sent] == [2]                                  # 1,104 pays for two shares
    assert not ac.trading_day(date(2027, 1, 26)) and ac.previous_trading_day(date(2027, 1, 27)) == date(2027, 1, 25)


def test_an_overfull_dip_fund_moves_to_the_pot(w):
    w.live().money(30000, "dip")
    day_run(w, "2026-01-01")
    assert w.pot("dip") == 27000 and w.pot() == 3000


# ---------------------------------------------------------------- the rule
def test_only_good_affordable_stocks_with_two_per_industry_are_chosen():
    picks = [pick("CORE", priority=80), pick("RES", priority=90, kind="reserve"), pick("OTHER", priority=95, kind=None),
             pick("IT1", industry="IT", priority=85), pick("IT2", industry="IT", priority=84), pick("IT3", industry="IT", priority=83),
             pick("LOW", priority=59), pick("ZONE", signal="BUY ZONE"), pick("DEAR", close=601.0), pick("BIG", close=3500.0, prices=(4000, 3000, 2000)),
             {**pick("STOP"), "plan": {**pick("STOP")["plan"], "stopped": "demerger"}}, {**pick("NOPLAN"), "plan": None}]
    out = {p["symbol"]: p["share"] for p in ac.chosen(picks, set(), C)}
    assert set(out) == {"CORE", "RES", "OTHER", "IT1", "IT2"} and sum(out.values()) == pytest.approx(1)
    assert out["CORE"] == pytest.approx(2 / 8.5) and out["RES"] == pytest.approx(1.5 / 8.5) and out["OTHER"] == pytest.approx(1 / 8.5)
    many = [pick(f"S{i:02d}", priority=90 - i) for i in range(12)]
    assert [p["symbol"] for p in ac.chosen(many, set(), C)] == [f"S{i:02d}" for i in range(8)]
    held = {f"H{i}" for i in range(11)}
    assert [p["symbol"] for p in ac.chosen(many + [pick("H1", priority=61)], held, C)] == ["S00", "H1"]      # room for one new stock


def test_the_stock_furthest_below_its_share_is_bought_or_saved_for():
    stocks = ac.chosen([pick("A"), pick("B", close=1159.0, prices=(1382, 1220, 1057))], set(), C)
    assert ac.daily_order(stocks, {}, 999.0, C) is None                                  # under the minimum order
    assert ac.daily_order(stocks, {"A": 1000.0}, 1100.0, C) is None                      # B is next and costs more than the pot: wait, no A
    o = ac.daily_order(stocks, {"A": 1000.0}, 1200.0, C)
    assert (o["symbol"], o["qty"], o["limit_price"]) == ("B", 1, 1164.7)                  # 0.5% over the close, on a 10 paise step
    o = ac.daily_order(stocks, {"B": 9000.0}, 9000.0, C)
    assert o["symbol"] == "A" and o["qty"] == 5 and o["qty"] * o["limit_price"] <= 3000  # never over the maximum order


def test_whole_shares_make_at_least_the_minimum_order():
    a = ac.chosen([pick("A", close=549.0, prices=(615, 542, 470))], set(), C)
    assert ac.daily_order(a, {}, 1050.0, C) is None and ac.daily_order(a, {}, 1110.0, C)["qty"] == 2


def test_the_limit_never_passes_the_part_price():
    assert ac.limit_price(599.0, 600.0, C) == 600.0 and ac.limit_price(500.0, 600.0, C) == 502.5 and ac.limit_price(123.74, 134.99, C) == 124.35
    assert ac.limit_price(5230.0, 5100.3, C) == 5100.0
    assert ac.limit_price(995.0, 995.05, C) == 995.0 and ac.limit_price(4900.0, 4900.4, C) == 4900.0      # just fell below a band: still the wider step


def test_dip_money_is_for_parts_two_and_three_once_each():
    at2 = pick("A", close=515.0, reached=2)
    assert ac.dip_order([pick("P1")], set(), 9000.0, C) is None
    o = ac.dip_order([at2], set(), 9000.0, C)
    assert (o["symbol"], o["part"], o["qty"]) == ("A", 2, 5) and o["limit_price"] <= 520
    assert ac.dip_order([at2], {("A", "2025-12-24", 2)}, 9000.0, C) is None
    assert ac.dip_order([{**at2, "close": 521.0}], set(), 9000.0, C) is None              # above part 2 again
    assert ac.dip_order([{**at2, "signal": "REJECT"}], set(), 9000.0, C) is None and ac.dip_order([{**at2, "signal": "BUY ZONE"}], set(), 9000.0, C)
    assert ac.dip_order([at2], set(), 900.0, C) is None


# ---------------------------------------------------------------- practice
def test_practice_orders_are_judged_on_the_real_prices_of_their_day(w):
    w.money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.run("2026-01-06T10:00:00")
    assert w.orders() == [("A", 5, 502.5, "daily", "OPEN")] and w.kite.sent == []
    before = w.pot()
    w.list("2026-01-06", pick("A"), track={"A": {"close": 505.0, "low": 502.6, "high": 510.0, "actions": []}})
    w.run("2026-01-07T09:45:00")
    o = ac.orders(w.db, "practice")[0]
    assert (o.status, o.filled_qty) == ("CANCELLED", 0) and w.pot() > before              # never down to the limit: the money is back
    w.db.query(AccumOrder).delete()
    w.list("2026-01-06", pick("A"))
    w.run("2026-01-07T09:50:00")
    w.list("2026-01-07", pick("A"), track={"A": {"close": 480.0, "low": 470.0, "high": 490.0, "actions": []}})
    w.run("2026-01-08")
    o = ac.orders(w.db, "practice")[0]
    assert (o.status, o.avg_price) == ("FILLED", 490.0) and o.charges == pytest.approx(o.qty * 490 * 0.0012, abs=0.01)


def test_nothing_is_bought_on_an_old_list_or_when_paused_or_outside_hours(w):
    w.money(3000)
    w.list("2026-01-02", pick("A"))
    w.run("2026-01-06")
    assert w.orders() == [] and "not from 05 Jan" in w.blocked()
    w.list("2026-01-05", pick("A"))
    ac.pause(w.db, True, datetime(2026, 1, 6, 9, 50))
    w.run("2026-01-06T09:55:00")
    assert w.orders() == [] and "paused" in w.blocked()
    ac.pause(w.db, False, datetime(2026, 1, 6, 10))
    w.run("2026-01-06T09:40:00")
    w.run("2026-01-06T14:31:00")
    assert w.orders() == []
    w.run("2026-01-06T10:00:00")
    assert len(w.orders()) == 1 and w.blocked() is None


# ---------------------------------------------------------------- Kite
def test_a_real_order_is_a_tagged_limit_order_and_is_sent_once(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.run("2026-01-06T09:50:00")
    (o,) = w.kite.sent
    assert (o["exchange"], o["transaction_type"], o["product"], o["order_type"], o["variety"], o["validity"]) == ("NSE", "BUY", "CNC", "LIMIT", "regular", "DAY")
    assert (o["quantity"], o["price"], o["tag"]) == (5, 502.5, "DIVBUY1")
    w.kite.fill(price=500.1)
    ac.settle_today(w.db, datetime(2026, 1, 6, 15, 20))
    r = ac.orders(w.db, "live")[0]
    assert (r.status, r.filled_qty, r.avg_price, r.charges) == ("FILLED", 5, 500.1, 1.5) and w.kite.cancelled == []


def test_what_is_not_filled_is_cancelled_and_the_money_returns(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    held = w.pot()
    w.kite.fill(qty=2, price=502.0)
    ac.settle_today(w.db, datetime(2026, 1, 6, 15, 20))
    r = ac.orders(w.db, "live")[0]
    assert w.kite.cancelled == ["K1"] and (r.status, r.filled_qty, r.reason) == ("FILLED", 2, "2 of 5 filled") and w.pot() > held + 1500


@pytest.mark.parametrize("arrived", [True, False])
def test_an_unclear_answer_is_looked_up_and_never_sent_again(w, arrived):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.kite.fail = TimeoutError("read timed out")
    w.kite.fail.arrived = arrived
    w.run("2026-01-06")
    assert w.orders()[0][-1] == "UNCLEAR"
    w.run("2026-01-06T09:50:00")
    assert len(w.kite.sent) == 1 and w.orders()[0][-1] == ("OPEN" if arrived else "UNCLEAR")
    assert arrived or "unclear" in w.blocked()
    ac.settle_today(w.db, datetime(2026, 1, 6, 15, 20))
    ac.settle_today(w.db, datetime(2026, 1, 6, 15, 35))
    assert w.orders()[0][-1] == "CANCELLED" and w.pot() == 3000 and len(w.kite.sent) == 1


def test_an_order_still_open_the_next_day_uses_the_evening_sync_or_asks(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.list("2026-01-06", pick("A"))
    w.kite.book = []                                                                    # Kite lists today's orders only
    w.run("2026-01-07")
    assert "/resolve 1 bought QTY PRICE" in w.blocked() and len(w.kite.sent) == 1
    now = datetime(2026, 1, 7, 10)
    assert "Use /resolve" in ac.resolve(w.db, ["1", "bought", "9", "500"], now) and "No unclear" in ac.resolve(w.db, ["7", "none"], now)
    w.db.add_all([SyncLog(run_at=datetime(2026, 1, 6, 15, 45), kind="kite", status="ok"),
                  Order(order_id="K1", tradingsymbol="A", exchange="NSE", transaction_type="BUY", quantity=5, filled_quantity=5, average_price=501.0, status="COMPLETE")])
    w.db.commit()
    w.run("2026-01-07T10:00:00")
    assert ac.orders(w.db, "live")[0].avg_price == 501.0 and w.blocked() is None


def test_after_an_unclear_dip_order_nothing_else_goes_out(w):
    w.live().money(3000)
    w.money(9000, "dip")
    w.list("2026-01-05", pick("A", close=515.0, reached=2), pick("B"))
    w.kite.fail = TimeoutError("x")
    w.run("2026-01-06")
    assert len(w.kite.sent) == 1 and [o[3:] for o in w.orders()] == [("dip", "UNCLEAR")] and "unclear" in w.blocked()


def test_the_owner_can_settle_an_unclear_order(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    assert "5 bought at ₹500.00" in ac.resolve(w.db, ["1", "bought", "5", "500"], datetime(2026, 1, 7, 9))
    assert w.orders()[0][-1] == "FILLED"


def test_refusals_low_funds_and_an_expired_login(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.kite.net = 100
    w.run("2026-01-06")
    assert w.kite.sent == [] and "only ₹100 free" in w.blocked()
    w.kite.net, w.kite.fail = 1e6, kx.TokenException("expired")
    w.run("2026-01-06T09:50:00")
    assert w.orders() == [] and "/login" in w.blocked()
    w.kite.fail = kx.PermissionException("IP not registered")
    w.run("2026-01-06T09:55:00")
    r = ac.orders(w.db, "live")[0]
    assert (r.status, r.reason) == ("REJECTED", "IP not registered") and w.pot() == 3000


def test_no_login_matters_only_when_something_is_due(w):
    def off(db):
        raise kite_service.NotConnected("no")
    w.live()
    w.mp.setattr(kite_service, "get_client", off)
    w.list("2025-12-31", pick("A"))
    w.run("2026-01-01")
    assert w.blocked() is None
    w.money(3000)
    w.run("2026-01-01T10:00:00")
    assert "not connected" in w.blocked() and w.orders() == []


def bought(w, amount, day="2026-01-01", symbol="Z"):
    w.db.add(AccumOrder(mode="live", day=date.fromisoformat(day), pot=f"x{symbol}", symbol=symbol, part=1, plan_start="", close=1, qty=1, limit_price=amount,
                        status="FILLED", filled_qty=1, avg_price=amount, charges=0, created_at=datetime(2026, 1, 1)))
    w.db.commit()


def test_saved_dip_money_is_used_in_bigger_orders_within_the_monthly_limit(w):
    w.live().money(27000, "dip")
    w.money(3000)
    w.kite.net = 1e6
    falls = [pick(s, close=515.0, reached=2, priority=90 - i) for i, s in enumerate("ABC")]
    for d in ("2026-01-05", "2026-01-06", "2026-01-07"):
        w.list(ac.previous_trading_day(date.fromisoformat(d)).isoformat(), *falls)
        w.run(d)
        w.kite.fill()
        for o in w.kite.book:
            o.update(status="COMPLETE", filled_quantity=o["quantity"], average_price=o["price"])
        ac.settle_today(w.db, datetime.fromisoformat(f"{d}T15:20"))
    dips = [o for o in ac.orders(w.db, "live") if o.pot == "dip"]
    assert [(o.symbol, o.qty) for o in dips] == [("A", 17), ("B", 11), ("C", 8)]             # a third of what is left each time: about 9,000, 6,100 and 4,200
    assert ac._bought(w.db, "live", date(2026, 1, 7), C) <= 25000


def test_an_order_is_made_smaller_to_fit_the_month(w):
    w.live().money(27000, "dip")
    bought(w, 20000)
    w.list("2026-01-08", pick("A", close=515.0, reached=2))
    w.run("2026-01-09")
    assert [o["quantity"] for o in w.kite.sent] == [9] and w.blocked() is None               # 5,000 left of 25,000


def test_the_monthly_limit_holds_and_is_told_once(w):
    sent, send = sender()
    w.live().money(60000)
    bought(w, 24500)
    for d in ("2026-01-09", "2026-01-12"):
        w.list(ac.previous_trading_day(date.fromisoformat(d)).isoformat(), pick("A"))
        w.run(d)
        ac.day_message(w.db, datetime.fromisoformat(f"{d}T15:35"), send)
    assert w.kite.sent == [] and "₹24,500 was bought this month and the monthly limit is ₹25,000" in w.blocked()
    assert len([t for t in sent if "monthly limit" in t]) == 1
    w.list("2026-01-30", pick("A"))
    w.run("2026-02-02")
    assert len(w.kite.sent) == 1 and w.blocked() is None                                     # a new month


def test_the_dip_fund_keeps_to_the_number_of_stocks(w):
    w.live().money(9000, "dip")
    for i in range(12):
        bought(w, 100, symbol=f"H{i}")
    w.list("2026-01-08", pick("NEW", close=515.0, reached=2), pick("H3", close=515.0, reached=2, priority=61))
    w.run("2026-01-09")
    assert [o["tradingsymbol"] for o in w.kite.sent] == ["H3"]


def test_practice_and_real_money_are_separate(w):
    w.money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.live().run("2026-01-06T09:50:00")
    assert w.kite.sent == [] and w.pot() == 0 and w.orders() == []


def test_the_purchases_stay_out_of_the_trading_journal(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.kite.fill()
    w.kite.book.append({**w.kite.book[0], "order_id": "MINE", "tag": None})
    sync.sync_kite(w.db)
    assert {t.account for t in w.db.query(JournalTrade)} == {"invest", "live"} and w.db.query(JournalTrade).count() == 2


# ---------------------------------------------------------------- what the owner sees
def test_added_money_must_be_free_in_kite(w):
    now = datetime(2026, 1, 5, 11)
    say = lambda *a: ac.add_money_text(w.db, list(a), now)
    assert "real orders are off" in say("5000") and w.db.query(AccumCash).count() == 0
    w.live().kite.net = 15000
    assert ac.funds(w.db, now) == {"free": 15000, "counted": 0, "can_add": 15000}
    assert "only ₹15,000 can be added" in say("15001") and "₹10,000 added" in say("₹10,000")
    assert ac.funds(w.db, now)["can_add"] == 5000 and "only ₹5,000 can be added" in say("5001")      # the same cash does not count twice
    assert "₹5,000 added" in say("5,000") and "only ₹0 can be added" in say("1")
    assert "₹2,000 taken out" in say("-2000") and "only ₹13,000 is left to take out" in say("-13001") and "₹13,000 taken out" in say("-13000")
    assert [round(w.pot(p)) for p in ac.POTS] == [0, 0, 0]
    assert all("whole rupees" in say(x) for x in ("5.5", "abc", "1e5", "--5", "99999999999")) and "amount is 0" in say("0")
    assert "₹15,000 can be added" in say() and [x["amount"] for x in ac._added_rows(w.db, "live")] == [-13000, -2000, 5000, 10000]


def test_the_money_history_adds_up_after_every_step(w):
    w.live().kite.net = 1e6
    ac.add_money(w.db, 15000, datetime(2026, 1, 1, 9))
    pots = lambda: sum(w.pot(p) for p in ac.POTS)
    for d in ac.month_days(date(2026, 1, 1))[:12]:
        w.list(ac.previous_trading_day(d).isoformat(), pick("A"), pick("B", close=515.0, reached=2))
        n = len(w.kite.sent)
        w.run(d.isoformat())
        k = ac.passbook(w.db, "live")
        assert k["left"] - k["reserved"] == pytest.approx(pots(), abs=0.02)                 # an open order only holds money
        for o in w.kite.book[n:]:
            o.update(status="COMPLETE", filled_quantity=o["quantity"], average_price=o["price"])
        ac.settle_today(w.db, datetime(d.year, d.month, d.day, 15, 20))
        k = ac.passbook(w.db, "live")
        assert k["reserved"] == 0 and k["left"] == pytest.approx(pots(), abs=0.02) == pytest.approx(k["added"] - k["spent"] - k["charges"])
    ac.add_money(w.db, -1000, datetime(2026, 1, 20, 16))
    ac.add_money(w.db, 5000, datetime(2026, 2, 2, 8))
    k = ac.passbook(w.db, "live")
    assert k["added"] == 19000 and k["left"] == pytest.approx(pots(), abs=0.02) and len(w.kite.sent) >= 3
    assert [(x["month"], x["added"]) for x in k["months"]] == [("2026-02", 5000), ("2026-01", 14000)]
    assert k["entries"][0] == {"day": "2026-02-02", "what": "added", "amount": 5000, "left": k["left"]} and k["entries"][1]["what"] == "taken out"
    assert k["entries"][-1]["left"] == 15000 and any(e.get("from") == "dip" for e in k["entries"])
    assert "Added ₹19,000 − spent ₹" in ac.status_message(w.db, datetime(2026, 2, 2, 9))


def test_taking_money_out_reaches_the_pot_last(w):
    w.live().money(1000)
    w.money(500, "dip")
    ac.add_money(w.db, -1400, datetime(2026, 1, 5, 11))
    assert w.pot("dip") == 80 and w.pot() == 20                                         # 420 is the dip fund's share
    with pytest.raises(ac.Blocked):
        ac.add_money(w.db, -101, datetime(2026, 1, 5, 11))


def test_the_kite_balance_is_read_daily_and_kept(w):
    now = datetime(2026, 1, 5, 15, 35)
    w.kite.net = 15000.4
    w.list("2026-01-02", pick("A"))
    w.run("2026-01-05")                                                                 # practice reads it too, and sends nothing
    assert ac.get_state(w.db, "cash") == {"free": 15000.4, "at": "2026-01-05T09:45"} and w.kite.sent == []
    assert "Free in Kite: ₹15,000" in ac.status_message(w.db, now) and ac.available(w.db, now)["short"] == 0
    w.live().run("2026-01-05T10:00:00")
    w.money(5000)
    counted = 5000
    w.kite.net = 1000
    k = ac.available(w.db, now)
    assert (k["free"], k["current"]) == (1000, True) and k["short"] == pytest.approx(counted - 1000, abs=1)
    assert "less than the money you added here" in ac.status_message(w.db, now)
    def off(db):
        raise kite_service.NotConnected("no")
    w.mp.setattr(kite_service, "get_client", off)
    k = ac.available(w.db, datetime(2026, 1, 6, 9))
    assert (k["free"], k["at"], k["current"]) == (1000, "2026-01-05T15:35", False) and "/login" in k["why"]
    assert "(on 05 Jan 15:35)" in ac.status_message(w.db, datetime(2026, 1, 6, 9))
    ac.set_state(w.db, "cash", None)
    assert ac.available(w.db, now)["free"] is None and "Free in Kite" not in ac.status_message(w.db, now)      # never known: not shown as 0


def test_money_returned_to_the_bank_is_told_with_the_amount(w):
    sent, send = sender()
    alert = lambda t: ac.cash_alert(w.db, datetime.fromisoformat(t), send)
    w.kite.net = 0
    assert not alert("2026-04-01T10:00")                                                # practice has no real money
    w.live().kite.net = 15000
    ac.add_money(w.db, 15000, datetime(2026, 4, 1, 10))
    assert not alert("2026-04-01T10:05")
    w.kite.net = 14950.5                                                                # an account fee
    assert not alert("2026-04-02T10:00") and ac.available(w.db, datetime(2026, 4, 2, 10))["short"] == 0
    w.kite.net = 0
    assert not alert("2026-04-06T09:40") and not alert("2026-04-05T10:00")                # before the window, a Sunday
    assert alert("2026-04-06T09:45") and not alert("2026-04-06T09:50") and "₹15,000 is missing in Kite" in sent[0] and "/addmoney -15000" in sent[0]
    w.kite.net = 4000
    assert alert("2026-04-07T09:45") and "add ₹11,000 in Kite" in sent[1]                 # part of it is back
    assert "₹11,000 of the money you added before is missing" in ac.add_money_text(w.db, ["4000"], datetime(2026, 4, 7, 10))
    w.kite.net = 15000
    assert alert("2026-04-07T11:00") and "again" in sent[2] and not alert("2026-04-07T11:05") and not alert("2026-04-08T10:00")
    w.kite.net = 9000
    assert alert("2026-04-08T11:00")
    ac.add_money(w.db, -6000, datetime(2026, 4, 8, 12))                                   # or go on with less
    assert alert("2026-04-08T12:05") and ac.available(w.db, datetime(2026, 4, 8, 13))["short"] == 0 and len(sent) == 5


def test_no_figure_from_kite_is_not_zero(w):
    sent, send = sender()
    w.live().kite.net = 15000
    ac.add_money(w.db, 15000, datetime(2026, 4, 1, 10))
    assert ac.available(w.db, datetime(2026, 4, 1, 10))["current"]
    for answer in (None, {}, {"net": None}):
        w.kite.margins = lambda segment=None: answer
        assert not ac.cash_alert(w.db, datetime(2026, 4, 2, 10), send)
        k = ac.available(w.db, datetime(2026, 4, 2, 10))
        assert (k["free"], k["current"]) == (15000, False)
    assert sent == []


def test_added_money_needs_the_kite_login(w):
    w.live()
    def off(db):
        raise kite_service.NotConnected("no")
    w.mp.setattr(kite_service, "get_client", off)
    assert "not connected" in ac.add_money_text(w.db, ["500"], datetime(2026, 1, 5, 11))
    from fastapi import HTTPException
    from app.routes import dividend as R
    for call in (lambda: R.funds(w.db), lambda: R.add_money(R.Money(amount=500), w.db)):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 409 and "/login" in e.value.detail
    w.mp.setattr(kite_service, "get_client", lambda db: w.kite)
    assert "₹500 added" in R.add_money(R.Money(amount=500), w.db)["message"]


def sender():
    sent = []
    return sent, lambda t: sent.append(t) or True


def test_practice_reports_only_its_orders_and_is_not_tracked(w):
    w.money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    sent, send = sender()
    assert not ac.day_message(w.db, datetime(2026, 1, 6, 15, 35), send)                   # the result comes the next day
    w.list("2026-01-06", pick("A"))
    w.run("2026-01-07")
    assert ac.day_message(w.db, datetime(2026, 1, 7, 15, 35), send)
    assert "practice, no real order" in sent[0] and "✅ A: bought 5 at ₹500.00" in sent[0]
    w.list("2026-02-02", pick("A", signal="REJECT", why="pays out 120%"))
    w.run("2026-02-03")
    ac.day_message(w.db, datetime(2026, 2, 3, 15, 35), send)
    assert not any("buying stopped" in t or "January" in t for t in sent)
    from app.routes.dividend import accumulation
    v = accumulation(w.db)                                                              # what the tab gets
    assert (v["live"], v["holdings"], v["orders"], v["payments"], v["invested"], v["pot"], v["yield_on_cost_pct"]) == (False, [], [], [], 0, 0, None)


def test_real_purchases_are_tracked_with_dividends_splits_and_yield_on_cost(w):
    w.live().money(3000)
    w.list("2026-01-05", pick("A"))
    w.run("2026-01-06")
    w.kite.fill(price=500.0)
    ac.settle_today(w.db, datetime(2026, 1, 6, 15, 20))
    sent, send = sender()
    assert ac.day_message(w.db, datetime(2026, 1, 6, 15, 35), send) and not ac.day_message(w.db, datetime(2026, 1, 6, 15, 36), send)
    acts = [{"ex": "2026-01-06", "dividend": 9.0}, {"ex": "2026-01-20", "dividend": 4.0}, {"ex": "2026-01-20", "dividend": 1.0},
            {"ex": "2026-01-28", "factor": 0.5}, {"ex": "2026-02-02", "dividend": 3.0}]
    a = pick("A", close=260.0, signal="REJECT", why="pays out 120%", next_ex="2026-07-10", next_ex_announced=True)
    w.list("2026-02-02", a, track={"A": {"close": 260.0, "actions": acts, "dps_year": 7.5}})
    v = ac.overview(w.db, datetime(2026, 2, 3, 12), "live")
    h = v["holdings"][0]
    assert (h["units"], h["cost"], h["value"], h["avg_cost"], h["target_pct"]) == (10, 2500, 2600, 250, None)
    assert v["payments"] == [{"symbol": "A", "ex": "2026-02-02", "amount": 30.0}, {"symbol": "A", "ex": "2026-01-20", "amount": 25.0}]    # none for the purchase day
    assert h["dividends"] == 55 and h["received_pct"] == pytest.approx(2.2) and h["year_income"] == 75
    assert h["yield_on_cost_pct"] == v["yield_on_cost_pct"] == pytest.approx(3.0) and (h["next_ex"], h["next_ex_announced"]) == ("2026-07-10", True)
    w.run("2026-02-03")
    assert ac.day_message(w.db, datetime(2026, 2, 3, 15, 35), send)
    assert "buying stopped, pays out 120%" in sent[1] and "January: ₹2,500 in 1 purchases, charges ₹2 (0.06%)" in sent[1]
    w.list("2026-02-03", a, track={"A": {"close": 260.0, "actions": acts, "dps_year": 7.5}})
    w.run("2026-02-04")
    assert not ac.day_message(w.db, datetime(2026, 2, 4, 15, 35), send)                   # said once, nothing new
    w.list("2026-02-04", pick("B"))                                                     # A has no data: its last figures stay
    assert ac.overview(w.db, datetime(2026, 2, 5, 12), "live")["dividends"] == 55
    w.list("2026-02-04", a)                                                             # no yearly figure: unknown, not 0%
    assert ac.overview(w.db, datetime(2026, 2, 5, 12), "live")["yield_on_cost_pct"] is None
    w.file.unlink()
    assert ac.overview(w.db, datetime(2026, 2, 5, 12), "live")["value"] == 2600
    w.mp.setattr(settings, "accumulate_live", False)                                     # back to practice: real holdings stay visible
    assert ac.overview(w.db, datetime(2026, 2, 5, 12), "live")["invested"] == 2500
