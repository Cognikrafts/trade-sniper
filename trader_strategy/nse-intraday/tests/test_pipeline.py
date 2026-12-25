"""Run with:  python -m unittest discover tests

All data here is invented. It checks the code, not whether the strategy makes money.
"""
import contextlib
import io
import sys
import tempfile
import unittest
import zipfile
from array import array
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backtest
import kite_data
import settings
import shortlist
from strategy import Candle, Context, Setup, Signal, Value, make_context, mirror


def path_day(points, start=555):
    """Candles from [(close, volume), ...], each opening at the previous close."""
    out, prev = [], points[0][0]
    for i, (p, v) in enumerate(points):
        out.append(Candle(start + i, prev, max(prev, p), min(prev, p), p, v))
        prev = p
    return out


def quiet_day(base, start=555):
    """Swings between base and base + 10 until 15:30."""
    return path_day([(base + abs((i % 20) - 10), 1000) for i in range(930 - start)], start)


def setup_day(base, after=None, volume=3000):
    """Leg up, pullback with an internal swing, rejection at 09:40, retest, then a rally."""
    p = [980, 987, 994, 1000, 1006,      1005, 1004, 1003, 1001, 1000,
         999, 997, 994, 995, 996,        997, 998, 998, 998, 998,
         997, 996, 994, 992, 989]
    points = [(x, 1000) for x in p]
    points += [(985.5, volume), (984.5, volume), (985, volume), (985.5, volume), (990, 500)]
    points += [(988, 800), (987, 800), (989, 800), (991, 800)]           # signal at 09:48
    points += [(x, 1000) for x in (after or [993, 996, 1000, 1003, 1007])]
    points = [(x + base - 1000, v) for x, v in points]
    head = path_day(points)
    return head + quiet_day(base + 2, 555 + len(head))


HISTORY = [quiet_day(1000 - 2 * i) for i in range(9, -1, -1)]


def flip(day):
    """Upside-down prices around 1000, kept positive."""
    return [Candle(c.m, 2000 - c.o, 2000 - c.l, 2000 - c.h, 2000 - c.c, c.v) for c in day]


def quietly(fn, *args, **kw):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = fn(*args, **kw)
    return result, out.getvalue()


class Rules(unittest.TestCase):
    def setUp(self):
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move

    def signals(self, history, day):
        ctx = make_context(history, self.cfg.strategy)
        s = Setup(ctx, self.cfg.strategy)
        return [(c.m, sig) for c in day if c.m < 645 and (sig := s.on_minute(c))]

    def test_long_signal(self):
        (m, sig), = self.signals(HISTORY, setup_day(1000))
        self.assertEqual((m, sig.side), (588, 1))
        self.assertTrue(984 < sig.stop < 984.5 and 1005.5 < sig.target < 1006)

    def test_short_is_the_mirror_image(self):
        (m, sig), = self.signals([flip(d) for d in HISTORY], flip(setup_day(1000)))
        (m2, long), = self.signals(HISTORY, setup_day(1000))
        self.assertEqual((m, sig.side), (m2, -1))
        self.assertAlmostEqual(sig.stop, 2000 - long.stop)
        self.assertAlmostEqual(sig.target, 2000 - long.target)

    def test_no_signal_on_low_volume(self):
        self.assertEqual(self.signals(HISTORY, setup_day(1000, volume=300)), [])

    def test_no_signal_when_zone_breaks(self):
        day = setup_day(1000)
        day[26] = day[26]._replace(l=982)                    # beyond 88.6%
        self.assertEqual(self.signals(HISTORY, day), [])

    def test_no_signal_when_first_low_breaks(self):
        day = setup_day(1000)
        day[31] = day[31]._replace(l=984.4)
        self.assertEqual(self.signals(HISTORY, day), [])

    def previous(self, last_day):
        """Setup at today's open, with the move allowed to begin in last_day."""
        self.cfg.strategy.leg_start = "previous"
        return Setup(make_context(HISTORY[:-1] + [last_day], self.cfg.strategy), self.cfg.strategy)

    def test_move_can_begin_in_the_previous_session(self):
        rise = path_day([(1000 + i * 40 / 374, 1000) for i in range(375)])
        s = self.previous(rise)
        self.assertEqual((s.lo, s.hi, s.hi_m), (1000, 1040, 929 - 1440))
        self.assertAlmostEqual(s.top, 1040 - 0.705 * 40)
        self.assertEqual((len(s.bars), s.five, s.touch_m, s.absorb), (75, [], None, None))
        s.on_minute(Candle(555, 1010, 1011, 1009, 1010, 1000))   # opens inside the zone
        self.assertEqual((s.touch_m, s.dead), (555, False))
        s.on_minute(Candle(556, 1010, 1010, 1004, 1005, 1000))   # beyond 88.6%
        self.assertTrue(s.dead)
        s.on_minute(Candle(557, 1005, 1041, 1005, 1041, 1000))   # a new high starts a new move
        self.assertEqual((s.hi, s.dead, s.touch_m), (1041, False, None))

    def test_short_mirrors_the_previous_session(self):
        rise = path_day([(1000 + i * 40 / 374, 1000) for i in range(375)])
        s = self.cfg.strategy
        s.leg_start = "previous"
        ctx = make_context([flip(d) for d in HISTORY[:-1] + [rise]], s)
        self.assertEqual(ctx.side, -1)
        self.assertAlmostEqual(Setup(ctx, s).top + 2000, self.previous(rise).top)

    def test_today_setting_ignores_the_previous_session(self):
        self.assertEqual(make_context(HISTORY, self.cfg.strategy).before, ())

    def test_new_high_after_the_low_is_not_a_pullback(self):
        """A candle can dip and then make the day's high. Its low came before that high."""
        s = settings.load().strategy
        setup = Setup(Context(1, Value(200, 210, 220), 10, {k: 1 for k in range(111, 187)}), s)
        lows = [100, 95, 96, 97, 98]                          # dips, then the last minute spikes
        highs = [101, 99, 100, 101, 170]
        for m in range(555, 560):
            setup.on_minute(Candle(m, 99, 101, 80, 100, 10))
        for i, m in enumerate(range(560, 565)):
            self.assertIsNone(setup.on_minute(Candle(m, lows[i], highs[i], lows[i], highs[i], 100)))
        self.assertTrue(setup.bottom <= 95 <= setup.top)      # the dip is inside the new zone
        self.assertIsNone(setup.absorb)

    def test_no_direction_when_value_is_flat(self):
        self.assertIsNone(make_context([quiet_day(1000)] * 10, self.cfg.strategy))

    def test_signals_do_not_see_the_future(self):
        a = setup_day(1000)
        b = a[:34] + [c._replace(o=1, h=9999, l=1, c=1, v=1) for c in a[34:]]
        self.assertEqual(self.signals(HISTORY, a)[0], self.signals(HISTORY, b)[0])


class Execution(unittest.TestCase):
    def setUp(self):
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move

    def day(self, today, history=HISTORY, n=1):
        ctx = make_context(history, self.cfg.strategy)
        self.stats = Counter()
        return backtest.run_day("2026-01-01", [(f"S{i}", ctx, today) for i in range(n)],
                                self.cfg, self.stats)

    def position(self, side=1, entry=100, stop=98, target=104):
        value = Value(50, 60, 70) if side > 0 else Value(-170, -160, -150)
        return backtest.Position("X", Context(side, value, 5, {}), 10, entry,
                                 Signal(side, stop, target), 600, self.cfg)

    def test_charges_for_one_lakh(self):
        self.assertAlmostEqual(backtest.charges(1e5, 1e5, self.cfg.costs), 82.7, delta=0.1)

    def test_size_respects_both_limits(self):
        for side in (1, -1):
            for entry in (105.0, 990.0, 4800.0):
                for pct in (0.1, 0.5, 2, 5):
                    stop = entry * (1 - side * pct / 100)
                    q = backtest.size(side, entry, stop, self.cfg.risk, self.cfg.costs)
                    fill = stop * (1 - side * self.cfg.costs.slippage_pct / 100)
                    loss = -backtest.net_pnl(side, q, entry, fill, self.cfg.costs)[0]
                    self.assertGreater(q, 0)
                    self.assertLessEqual(loss, 500)
                    self.assertLessEqual(q * entry, 100000)

    def test_fills_at_next_open_and_hits_target(self):
        t, = self.day(setup_day(1000))
        self.assertEqual((t["in"], t["reason"]), ("09:49", "target"))
        self.assertAlmostEqual(t["entry"], 991 * 1.0003, places=2)
        self.assertGreater(t["pnl"], 0)

    def test_short_trade_wins_too(self):
        t, = self.day(flip(setup_day(1000)), [flip(d) for d in HISTORY])
        self.assertEqual((t["side"], t["reason"]), ("SHORT", "target"))
        self.assertGreater(t["pnl"], 0)

    def test_losing_trade_stays_near_limit(self):
        t, = self.day(setup_day(1000, after=[988, 985, 983, 981]))
        self.assertEqual(t["reason"], "stop")
        self.assertTrue(-500.5 <= t["pnl"] < -300)

    def test_one_position_at_a_time(self):
        self.assertEqual(len(self.day(setup_day(1000), n=3)), 1)
        self.assertEqual(self.stats["skipped: already in a trade"], 2)

    def test_stop_wins_when_both_are_hit(self):
        for side, stop, target in ((1, 98, 104), (-1, 102, 96)):
            result = self.position(side, stop=stop, target=target).step(
                Candle(600, 100, 105, 95, 100, 1))
            self.assertEqual(result[1], "stop")

    def test_gap_through_stop_fills_at_the_open(self):
        price, _ = self.position().step(Candle(600, 95, 96, 94, 95, 1))
        self.assertAlmostEqual(price, 95 * 0.9997)

    def test_closed_by_flat_time(self):
        price, reason = self.position().step(Candle(910, 101, 101, 101, 101, 1))
        self.assertEqual(reason, "end of day")


class Shortlist(unittest.TestCase):
    OLD = ("SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP\n"
           "AAA,EQ,1,110,100,105,1,1,1,5000,01-JAN-2024\nBBB,BE,1,2,1,1,1,1,1,1,01-JAN-2024\n")
    NEW = ("TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal\n"
           "2024-01-02,AAA,EQ,110,100,105,5000\n")
    FULL = ("SYMBOL, SERIES, DATE1, HIGH_PRICE, LOW_PRICE, CLOSE_PRICE, TURNOVER_LACS\n"
            "AAA, EQ, 03-Jan-2024, 110, 100, 105, 0.05\n")

    def test_reads_all_layouts_and_zips(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "new.csv").write_text(self.NEW)
            Path(d, "full.csv").write_text(self.FULL)
            Path(d, "junk.csv").write_text("a,b\n1,2\n")
            with zipfile.ZipFile(Path(d, "old.zip"), "w") as z:
                z.writestr("old.csv", self.OLD)
            data, bad = shortlist.read_bhavcopy(d, "2024-01", "2024-01")
        self.assertEqual(list(data["2024-01"]), ["AAA"])
        days = shortlist.by_day(data["2024-01"]["AAA"])
        self.assertEqual({v[0] for v in days.values()}, {5000})
        self.assertEqual(len(days), 3)
        self.assertEqual(len(bad), 1)
        self.assertIn("(columns: A, B)", bad[0])

    def test_renamed_stock_keeps_its_history(self):
        def row(day, symbol, isin, price):
            return f"{day},{symbol},EQ,{price + 5},{price - 5},{price},5000,{isin}\n"
        head = "TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal,ISIN\n"
        with tempfile.TemporaryDirectory() as d:
            # OLD becomes NEW halfway through January. KEEP only gets a new ISIN, as after a split.
            Path(d, "2024-01-03.csv").write_text(head + row("2024-01-03", "OLD", "IN1", 100)
                                                 + row("2024-01-03", "KEEP", "IN2", 200))
            Path(d, "2024-01-20.csv").write_text(head + row("2024-01-20", "NEW", "IN1", 110)
                                                 + row("2024-01-20", "KEEP", "IN3", 100))
            data, _ = shortlist.read_bhavcopy(d, "2024-01", "2024-01")
        self.assertEqual(set(data["2024-01"]), {"NEW", "KEEP"})
        for symbol in ("NEW", "KEEP"):
            self.assertEqual(len(shortlist.by_day(data["2024-01"][symbol])), 2)

    def test_month_from_file_name(self):
        for name, month in (
                ("cm05JAN2024bhav.csv.zip", "2024-01"), ("a/2019/cm31DEC2020bhav.csv", "2020-12"),
                ("BhavCopy_NSE_CM_0_0_0_20240708_F_0000.csv.zip", "2024-07"),
                ("sec_bhavdata_full_20122023.csv", "2023-12"), ("2023-05-31.csv", "2023-05"),
                ("bhav_010124.csv", None), ("2024.csv", None), ("all.csv", None)):
            self.assertEqual(shortlist.file_month(name), month, name)

    def test_uses_only_earlier_months(self):
        s = settings.load().shortlist
        def month(m, a, b):
            return {x: array("d", [n for d in range(1, 21) for n in
                                     (date(2024, m, d).toordinal(), v, 2.0, 500)])
                    for x, v in (("A", a), ("B", b))}
        data = {f"2024-0{m}": month(m, 100, 50) for m in (1, 2, 3)}
        self.assertEqual(shortlist.pick(data, "2024-04", s), ["A", "B"])
        data["2024-04"] = month(4, 1, 10**9)
        self.assertEqual(shortlist.pick(data, "2024-04", s), ["A", "B"])
        self.assertIsNone(shortlist.pick(data, "2024-03", s))


class FakeKite:
    """Rising quiet days with a full setup every third day."""

    def __init__(self):
        self.calls = 0

    def instruments(self):
        return {"AAA": "1"}

    def candles(self, token, month):
        self.calls += 1
        out, d = [], date.fromisoformat(month + "-01")
        while f"{d:%Y-%m}" == month:
            if d.weekday() < 5:
                n = d.toordinal() - 738000
                day = setup_day(1000 + 2 * n) if n % 3 == 0 else quiet_day(1000 + 2 * n)
                out += [[f"{d}T{c.m // 60:02d}:{c.m % 60:02d}:00+0530", c.o, c.h, c.l, c.c, c.v]
                        for c in day]
            d += timedelta(days=1)
        return out


class EndToEnd(unittest.TestCase):
    def test_whole_pipeline_and_single_use_holdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = settings.load()
            cfg.strategy.leg_start = "today"        # the invented days hold a whole move
            bhav = Path(tmp, "bhav")
            bhav.mkdir()
            cfg.data.bhavcopy_dir, cfg.data.data_dir = str(bhav), Path(tmp, "data")
            cfg.data.years, cfg.validation.holdout_months = 1, 3
            rows = ["TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal"]
            d = date(2024, 9, 1)
            while d < date(2026, 1, 1):
                if d.weekday() < 5:
                    rows += [f"{d},AAA,EQ,1030,1000,1010,900", f"{d},GONE,EQ,1030,1000,1010,800"]
                d += timedelta(days=1)
            Path(bhav, "all.csv").write_text("\n".join(rows))

            picks, _ = quietly(shortlist.build, cfg, date(2026, 1, 15))
            self.assertEqual((min(picks), max(picks), len(picks)), ("2025-01", "2025-12", 12))
            kite = FakeKite()
            (missing, _), _ = quietly(kite_data.download, cfg, kite)
            self.assertEqual((missing, kite.calls), (["GONE"], 13))
            quietly(kite_data.download, cfg, kite)
            self.assertEqual(kite.calls, 13)                 # re-running fetches nothing

            _, text = quietly(backtest.main, [], cfg)
            self.assertIn("DEVELOPMENT: 9 months", text)
            self.assertNotIn("HELD BACK", text)
            self.assertIn("GONE", text)
            saved = Path(cfg.data.data_dir, "trades.csv").read_text().splitlines()
            self.assertGreater(len(saved), 5)
            self.assertTrue(all(x[:7] < "2025-10" for x in saved[1:]))

            _, text = quietly(backtest.main, ["--final"], cfg)
            self.assertIn("HELD BACK: 3 months", text)
            with self.assertRaises(SystemExit):
                quietly(backtest.main, ["--final"], cfg)


if __name__ == "__main__":
    unittest.main()
