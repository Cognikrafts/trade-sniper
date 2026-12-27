"""python -m unittest test_rce     (made-up candles, no market data needed)"""
import random
import unittest
from collections import Counter
from types import SimpleNamespace as NS

import rce_backtest as b
from rules import Structure, find, settings
from strategy import Candle

FLAT = 910


def C(m, o, h, l, c):
    return Candle(m, o, h, l, c, 100.0)


def neg(c):
    return Candle(c.m, -c.o, -c.l, -c.h, -c.c, c.v)


def order(d=1):
    return NS(d=d, m=600, entry=100.0 * d, stop=99.0 * d, target=104.0 * d)


def walk(seed, days=6):
    rnd, p, out = random.Random(seed), 1000.0, []
    for n in range(days):
        day = []
        for m in range(555, 930):
            o = p
            p += rnd.gauss(0, .8) + (rnd.choice((-4, 4)) if rnd.random() < .04 else 0)
            day.append(C(m, o, max(o, p) + rnd.random() * .3, min(o, p) - rnd.random() * .3, p))
        out.append((f"2025-01-{n + 1:02d}", day))
    return out


class Rules(unittest.TestCase):
    def test_choch_then_bos(self):
        s, seen = Structure(1), []
        for i, p in enumerate([10, 12, 11, 13, 12, 14, 11.5, 10.5, 11.2, 10]):
            e = s.add(p + .1, p - .1, p)
            if e:
                seen.append((i, *e))
        self.assertEqual(seen, [(3, "CHOCH", 1), (5, "BOS", 1), (6, "CHOCH", -1), (9, "BOS", -1)])

    def test_mirrored_prices_give_mirrored_setups(self):
        days = walk(1)
        up, down = set(), set()
        a = find(days, bos=up)
        z = find([(d, [neg(c) for c in cs]) for d, cs in days], bos=down)
        self.assertGreater(sum(r["fvg"] for r in a), 5)
        self.assertEqual([(r["date"], r["m"], r["d"], r["fvg"]) for r in a],
                         [(r["date"], r["m"], -r["d"], r["fvg"]) for r in z])
        self.assertEqual(up, {(d, m, -s) for d, m, s in down})

    def test_no_look_ahead(self):
        days = walk(2)
        full_bos, cut_bos = set(), set()
        full = find(days, bos=full_bos)
        cut = find(days[:4] + [(days[4][0], days[4][1][:150])], bos=cut_bos)
        self.assertEqual(full[:len(cut)], cut)
        end = (days[4][0], days[4][1][149].m)
        self.assertEqual({x for x in full_bos if x[:2] <= end}, cut_bos)


class Plan(unittest.TestCase):
    def setup_row(self, **kw):
        return {**dict(d=1, m=600, fvg=True, t15=1, stop_line=99.0, broke_line=True, entry=100.02,
                       targets=[101.0, 103.0, 106.0, 110.0]), **kw}

    def test_order(self):
        o, why = b.plan(self.setup_row())
        self.assertIsNone(why)
        self.assertEqual(o.entry, 100.05)                      # rounded towards the market
        self.assertAlmostEqual(o.stop, 100.05 - 1.05 * 1.05)
        self.assertEqual(o.target, 106.0)                      # nearest at 4R or more

    def test_short_order(self):
        o, _ = b.plan(self.setup_row(d=-1, t15=-1, stop_line=101.0, entry=99.98, targets=[97.0, 94.0, 90.0]))
        self.assertEqual((o.entry, o.target), (99.95, 94.0))
        self.assertAlmostEqual(o.stop, 99.95 + 1.05 * 1.05)

    def test_skips(self):
        for kw, why in ((dict(fvg=False), "no gap"), (dict(t15=-1), "against"),
                        (dict(stop_line=None), "trend line"), (dict(broke_line=False), "trend line"),
                        (dict(stop_line=99.9), "too close"), (dict(targets=[103.0]), "4R")):
            self.assertIn(why, b.plan(self.setup_row(**kw))[1])


class Follow(unittest.TestCase):
    def both(self, candles, bos=(), **want):
        """The same story as a long and, mirrored, as a short."""
        a = b.follow(order(), candles, set(bos), FLAT, 0)
        z = b.follow(order(-1), [neg(c) for c in candles], set(bos), FLAT, 0)
        # a mirrored short has d=-1 on already negated prices
        self.assertEqual((a[0], a[1], a[4]), (z[0], z[1], z[4]))
        for x, y in ((a[2], z[2]), (a[3], z[3])):
            self.assertEqual(x, None if y is None else -y)
        return a

    def test_touch_is_not_a_fill(self):
        r = self.both([C(601, 101, 101, 100, 101)] + [C(m, 101, 101, 100.5, 101) for m in range(602, 640)])
        self.assertEqual((r[0], r[1], r[4]), (None, 631, "order expired"))

    def test_signal_candle_cannot_fill(self):
        r = self.both([C(600, 101, 101, 98, 101), C(601, 101, 101, 100.5, 101)])
        self.assertIsNone(r[0])

    def test_target(self):
        r = self.both([C(601, 101, 101, 99.9, 101), C(602, 101, 104.1, 101, 104)])
        self.assertEqual(r, (601, 602, 100, 104, "target"))

    def test_target_needs_trade_through(self):
        r = self.both([C(601, 101, 101, 99.9, 101), C(602, 101, 104, 101, 103)])
        self.assertEqual(r[4], "data ended")

    def test_stop_in_fill_minute(self):
        self.assertEqual(self.both([C(601, 101, 101, 98.5, 101)]), (601, 601, 100, 99, "stop"))

    def test_stop_before_target(self):
        r = self.both([C(601, 101, 101, 99.9, 101), C(602, 101, 105, 98, 100)])
        self.assertEqual(r[3:], (99, "stop"))

    def test_gap_through_stop(self):
        r = self.both([C(601, 101, 101, 99.9, 101), C(602, 97, 98, 96, 97)])
        self.assertEqual(r[3:], (97, "stop"))

    def test_breakeven_only_after_bos(self):
        story = [C(601, 101, 101, 99.9, 101), C(602, 101, 102, 100.5, 102), C(603, 102, 102, 99.5, 99.6),
                 C(604, 99.6, 104.5, 99.5, 104)]
        self.assertEqual(self.both(story)[4], "target")
        self.assertEqual(self.both(story, [602]), (601, 603, 100, 100, "breakeven"))
        self.assertEqual(self.both(story, [601])[4], "target")  # a BOS in the fill minute doesn't count

    def test_target_first_cancels(self):
        r = self.both([C(601, 101, 104, 101, 103), C(602, 103, 103, 99, 100)])
        self.assertEqual(r[4], "target reached before entry")

    def test_end_of_day(self):
        r = self.both([C(601, 101, 101, 99.9, 101), C(FLAT, 102, 103, 101, 102)])
        self.assertEqual(r[1:], (FLAT, 100, 102, "end of day"))

    def test_slippage_hurts_both_sides(self):
        cs = [C(601, 101, 101, 98.5, 101)]
        self.assertAlmostEqual(b.follow(order(), cs, set(), FLAT, 1)[3], 99 * .99)
        o = NS(d=-1, m=600, entry=100.0, stop=101.0, target=96.0)
        self.assertAlmostEqual(b.follow(o, [C(601, 99, 101.5, 99, 100)], set(), FLAT, 1)[3], 101 * 1.01)


class Account(unittest.TestCase):
    def o(self, m, result, rank=0, day="2025-01-01"):
        return NS(date=day, sym=f"S{m}", rank=rank, d=1, m=m, qty=100, entry=100.0, stop=99.0, target=104.0, result=result)

    def test_one_at_a_time_and_two_a_day(self):
        win, none = lambda m, e: (m, e, 100.0, 104.0, "target"), (None, 630, None, None, "order expired")
        stats = Counter()
        t = b.trade_all([self.o(600, none), self.o(610, win(611, 640)), self.o(630, win(631, 650)),
                         self.o(640, win(641, 645)), self.o(650, win(651, 660), rank=2),
                         self.o(700, win(701, 710)), self.o(600, win(601, 610), day="2025-01-02")],
                        settings.load(), stats)
        self.assertEqual([x["symbol"] for x in t], ["S630", "S650", "S600"])
        self.assertEqual(stats["skipped: already busy"], 2)
        self.assertEqual(stats["skipped: daily limit"], 1)
        self.assertLess(t[0]["pnl"], 400)                       # charges come off
        self.assertAlmostEqual(t[0]["gross_r"], 4, 2)

    def test_held_back_months_are_refused(self):
        cfg = settings.load()
        self.assertEqual(b.development_months(cfg, settings.read_shortlist(cfg))[-1], "2026-05")
        with self.assertRaises(SystemExit):
            b.development_months(cfg, {f"2026-{m:02d}": [] for m in range(1, 13)})


if __name__ == "__main__":
    unittest.main()
