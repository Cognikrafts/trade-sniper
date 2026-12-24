"""Run with:  pytest test_orderflow_bot.py   (or: python test_orderflow_bot.py)"""
import sys
import types
from dataclasses import replace

import orderflow_bot as bot


def run(case="win", short=False, cfg=None, **kw):
    cfg = cfg or bot.Config()
    e = bot.Engine(cfg, bot.PaperBroker(cfg), verbose=False, **kw)
    for t in bot.demo_ticks(short, case):
        e.on_tick(*t)
    return e


def test_long_and_short_are_mirror_images():
    a, b = run().trades, run(short=True).trades
    assert len(a) == len(b) == 1
    assert (a[0]["side"], b[0]["side"]) == ("LONG", "SHORT")
    assert a[0]["reason"] == b[0]["reason"] == "target"
    assert a[0]["pnl_usd"] == b[0]["pnl_usd"] > 0


def test_no_trade_when_a_rule_fails():
    for case in ("low_volume", "breaks_886", "no_retest"):
        for short in (False, True):
            e = run(case, short)
            assert not e.trades and e.broker.pos is None, case


def test_stop_limits_loss():
    t = run("loss").trades[0]
    assert t["reason"] == "stop" and -1.2 < t["r"] < -0.9


def test_failed_reclaim_moves_to_breakeven():
    t = run("no_reclaim").trades[0]
    assert t["reason"] == "breakeven" and abs(t["r"]) < 0.1


def test_risk_gates():
    base = bot.Config()
    for change in ({"max_trades_day": 0}, {"max_consec_losses": 0}, {"risk_usd": 10.0},
                   {"min_rr": 50.0}, {"news": (bot.time(9, 55),)}, {"entry_end": bot.time(9, 50)}):
        assert not run(cfg=replace(base, **change)).trades, change


def test_restart_restores_limits():
    e = bot.Engine(bot.Config(), None)
    e.restore([{"pnl_usd": "-50", "r": "-1"}, {"pnl_usd": "-50", "r": "-1"}])
    assert (e.n_trades, e.losses_in_row, e.day_pnl) == (2, 2, -100)


def test_value_area():
    v = bot.value_area({1: 5, 2: 20, 3: 50, 4: 20, 5: 5}, 1.0, 0.7)
    assert v.poc == 3 and v.val >= 2 and v.vah <= 4


def test_aggressor_classification():
    c = bot.TickClassifier()
    c.quote(100, 100.25)
    assert c.side(100.25) == 1 and c.side(100) == -1


# ---- mock Interactive Brokers ---------------------------------------------- #
class Obj:
    def __init__(self, **k):
        self.__dict__.update(k)


class FakeTrade:
    def __init__(self, order):
        self.order, self.qty = order, 0
        self.orderStatus = Obj(status="Submitted", avgFillPrice=0.0)

    def filled(self):
        return self.qty

    def fill(self, price):
        self.qty = self.order.totalQuantity
        self.orderStatus.status, self.orderStatus.avgFillPrice = "Filled", price


class FakeIB:
    def __init__(self, fill_entry=True):
        self.fill_entry, self.trades, self.price = fill_entry, [], 100.0

    def sleep(self, s):
        bot.clock.sleep(min(s, 0.001))

    def bracketOrder(self, action, qty, limit, tp, sl):
        other = "SELL" if action == "BUY" else "BUY"
        return [Obj(action=action, totalQuantity=qty, lmtPrice=limit, kind="entry"),
                Obj(action=other, totalQuantity=qty, lmtPrice=tp, kind="tp"),
                Obj(action=other, totalQuantity=qty, auxPrice=sl, kind="sl")]

    def placeOrder(self, contract, order):
        for t in self.trades:
            if t.order is order:
                return t
        t = FakeTrade(order)
        self.trades.append(t)
        if order.kind == "market" or (order.kind == "entry" and self.fill_entry):
            t.fill(self.price)
        return t

    def cancelOrder(self, order):
        next(t for t in self.trades if t.order is order).orderStatus.status = "Cancelled"


sys.modules.setdefault("ib_async", types.SimpleNamespace(
    MarketOrder=lambda action, qty: Obj(action=action, totalQuantity=qty, kind="market")))


def make(fill=True):
    ib = FakeIB(fill)
    return ib, bot.IBKRBroker(bot.Config(), ib, None)


def test_ibkr_entry_stop_move_and_stop_fill():
    ib, b = make()
    assert b.enter(1, 2, 100.0, 90.0, 120.0, 0).entry == 100.0
    b.move_stop(100.0, "breakeven")
    assert b.sl.order.auxPrice == 100.0 and len(ib.trades) == 3
    assert b.poll(105, 1) is None
    b.sl.fill(100.0)
    b.tp.orderStatus.status = "Cancelled"
    assert b.poll(100, 2)["reason"] == "breakeven" and b.pos is None


def test_ibkr_close_cancels_children_then_flattens():
    ib, b = make()
    b.enter(-1, 1, 100.0, 110.0, 80.0, 0)
    ib.price = 95.0
    t = b.close(95.0, 1, "end of day")
    assert t["pnl_usd"] == 8.5 and b.pos is None
    assert ib.trades[-1].order.action == "BUY" and ib.trades[-1].order.kind == "market"
    assert {b.tp.orderStatus.status, b.sl.orderStatus.status} == {"Cancelled"}


def test_ibkr_lost_stop_forces_exit():
    ib, b = make()
    b.enter(1, 1, 100.0, 90.0, 120.0, 0)
    b.sl.orderStatus.status = "Cancelled"
    assert b.poll(101, 1)["reason"] == "stop order lost" and b.pos is None


def test_ibkr_unfilled_and_partial_entries_end_flat():
    real, bot.clock = bot.clock, types.SimpleNamespace(
        monotonic=lambda c=iter(range(10**6)): next(c), sleep=lambda s: None, time=bot.clock.time)
    try:
        ib, b = make(fill=False)
        assert b.enter(1, 2, 100.0, 90.0, 120.0, 0) is None and b.pos is None
        assert all(t.order.kind != "market" for t in ib.trades)
        ib, b = make(fill=False)
        place = ib.placeOrder

        def partial(contract, order):
            t = place(contract, order)
            if order.kind == "entry":
                t.qty = 1
            return t
        ib.placeOrder = partial
        assert b.enter(1, 2, 100.0, 90.0, 120.0, 0) is None
        assert ib.trades[-1].order.kind == "market" and ib.trades[-1].order.totalQuantity == 1
    finally:
        bot.clock = real


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok  ", name)
