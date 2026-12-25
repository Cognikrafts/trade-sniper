"""Paper trading against a simulated market, clock and Telegram. Nothing leaves this PC."""
import contextlib
import csv
import io
import json
import sys
import tempfile
import threading
import unittest
from collections import Counter
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backtest
import ledger
import login
import settings
import shortlist
import trade
from kite_data import KiteError
from strategy import make_context
from telegram import Telegram
from test_pipeline import HISTORY, flip, quiet_day, setup_day

TODAY = date(2026, 1, 15)                                     # a Thursday


class SimClock:
    def __init__(self, hhmm="08:40", day=TODAY):
        self.t = datetime.combine(day, datetime.strptime(hhmm, "%H:%M").time(), login.IST)
        self.events = []                                      # [(minute, function)]

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += timedelta(seconds=seconds)
        for event in [e for e in self.events if self.t.hour * 60 + self.t.minute >= e[0]]:
            self.events.remove(event)
            event[1]()


class Market:
    """A fake Kite. Each minute shows its open, high, low, then close."""

    def __init__(self, clock, today, history=HISTORY):
        self.clock, self.token, self.down, self.requests = clock, None, (0, 0), 0
        self.today, self.past = today, {}
        d, days = TODAY, list(history)
        while days:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                self.past[str(d)] = days.pop()

    def instruments(self):
        return {s: s for s in self.today}

    def check_login(self):
        if self.token != "good":
            raise KiteError("bad token", 403)

    @staticmethod
    def rows(day, candles):
        return [[f"{day}T{c.m // 60:02d}:{c.m % 60:02d}:00+0530", c.o, c.h, c.l, c.c, c.v]
                for c in candles]

    def candles_between(self, token, first, last, tries=5):
        out = []
        for d, candles in sorted(self.past.items()):
            if str(first) <= d <= str(last):
                out += self.rows(d, candles)
        if str(first) <= str(TODAY) <= str(last):
            m = self.clock.now().hour * 60 + self.clock.now().minute
            out += self.rows(TODAY, [c for c in self.today[token] if c.m <= m])
        return out

    def quotes(self, symbols):
        self.requests += 1
        now = self.clock.now()
        m = now.hour * 60 + now.minute
        if self.down[0] <= m < self.down[1]:
            raise KiteError("offline")
        out = {}
        for s in symbols:
            past = [c for c in self.today[s] if c.m < m]
            cur = next((c for c in self.today[s] if c.m == m), None)
            when = now
            prices = [cur.o, cur.h, cur.l, cur.c][:1 + now.second // 15] if cur else []
            if not prices and past:
                when = now.replace(hour=past[-1].m // 60, minute=past[-1].m % 60, second=59)
            if not prices and not past:
                out[s] = {"last_trade_time": "2026-01-14 15:29:59", "last_price": 1, "volume": 9,
                          "ohlc": {"open": 1, "high": 1, "low": 1}}
                continue
            seen = prices or [past[-1].c]
            out[s] = {
                "last_trade_time": f"{when:%Y-%m-%d %H:%M:%S}", "last_price": seen[-1],
                "volume": sum(c.v for c in past) + (cur.v * len(prices) / 4 if cur else 0),
                "ohlc": {"open": self.today[s][0].o,
                         "high": max([c.h for c in past] + prices),
                         "low": min([c.l for c in past] + prices)}}
        return out


class FakeTelegram:
    def __init__(self):
        self.sent, self.files = [], {}

    def send(self, text):
        self.sent.append(text)

    def send_file(self, path):
        self.files[path.name] = path.read_text(encoding="utf-8")

    def flush(self, seconds=0):
        return True


class Paper(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = settings.load()
        self.cfg.strategy.leg_start = "today"        # the invented days hold a whole move
        self.cfg.data.data_dir = Path(tmp.name)
        self.tg = FakeTelegram()

    def start(self, today, history=HISTORY, at="08:40", login_at=526):
        self.clock = SimClock(at)
        self.market = Market(self.clock, today, history)
        shortlist.write_picks(self.cfg.data.data_dir / "live_shortlist.csv",
                              {"2026-01": list(today)})
        if login_at:
            self.clock.events.append(
                (login_at, lambda: login.save(self.cfg, "good", str(TODAY))))
        return self.trader()

    def trader(self):
        self.market.token = None
        return trade.Trader(self.cfg, self.market, self.tg, self.clock)

    def run_quietly(self, trader):
        with contextlib.redirect_stdout(io.StringIO()):
            trader.run()

    def rows(self, name):
        return ledger.read(self.cfg.data.data_dir / "ledger" / name)

    def expected(self, today, history=HISTORY):
        ctx = make_context(history, self.cfg.strategy)
        return backtest.run_day(str(TODAY), [(s, ctx, c) for s, c in today.items()],
                                self.cfg, Counter())

    def said(self, text):
        return [m for m in self.tg.sent if text in m]

    def test_paper_matches_backtest(self):
        flipped = [flip(d) for d in HISTORY]
        for day, history, word in (
                (setup_day(1000), HISTORY, "PROFIT BOOKED"),
                (setup_day(1000, after=[988, 985, 983, 981]), HISTORY, "LOSS BOOKED"),
                (flip(setup_day(1000)), flipped, "PROFIT BOOKED")):
            with self.subTest(word=word):
                self.setUp()
                self.run_quietly(self.start({"AAA": day}, history))
                want, = self.expected({"AAA": day}, history)
                got, = self.rows("trades.csv")
                self.assertEqual({k: str(v) for k, v in want.items()},
                                 {k: got[k] for k in want})
                self.assertEqual(len(self.said("TRADE OPENED")), 1)
                self.assertEqual(len(self.said(word)), 1)
                self.assertEqual(len(self.said("no open positions")), 1)

    def test_messages_and_files(self):
        self.run_quietly(self.start({"AAA": setup_day(1000), "BBB": setup_day(1000)}))
        self.assertIn("log in", self.tg.sent[0])
        self.assertIn("Long only: AAA, BBB", self.tg.sent[1])
        self.assertIn("DAY SUMMARY", self.tg.sent[-1])
        self.assertEqual(list(self.tg.files), [
            "trades.csv", f"shortlist_{TODAY}.csv", f"daily_{TODAY}.csv"])
        results = {r["symbol"]: r["result"] for r in self.rows("shortlist.csv")}
        self.assertEqual(results, {"AAA": "traded", "BBB": "skipped: already in a trade"})
        day, = self.rows("daily.csv")
        self.assertEqual((day["trades"], day["wins"], day["watched"]), ("1", "1", "2"))
        self.assertAlmostEqual(float(day["balance"]), 50000 + float(day["net"]), places=2)

    def test_square_off_at_end_of_day(self):
        day = setup_day(1000)[:34]
        day += [c._replace(m=589 + i, o=991, h=991.2, l=990.8, c=991)
                for i, c in enumerate(quiet_day(1000, 589))]
        self.run_quietly(self.start({"AAA": day}))
        self.assertEqual(self.rows("trades.csv")[0]["reason"], "end of day")
        self.assertEqual(self.rows("trades.csv")[0]["out"], "15:10")
        self.assertEqual(len(self.said("SQUARED OFF, LOSS BOOKED")), 1)

    def test_no_login_means_no_trading(self):
        self.run_quietly(self.start({"AAA": setup_day(1000)}, login_at=None))
        self.assertEqual(len(self.said("Please log in")), 2)
        self.assertEqual(len(self.said("NOT TRADING TODAY: no Kite login")), 1)
        self.assertEqual(self.rows("trades.csv"), [])
        self.assertEqual(len(self.tg.files), 3)

    def test_holiday(self):
        self.run_quietly(self.start({"AAA": []}))
        self.assertEqual(len(self.said("Market looks closed")), 1)
        self.assertEqual(self.said("TRADE OPENED"), [])

    def crash_at(self, minute, today):
        def boom():
            raise RuntimeError("crash")
        trader = self.start(today)
        self.clock.events.append((minute, boom))
        with self.assertRaises(RuntimeError):
            self.run_quietly(trader)

    def test_restart_with_open_trade_gives_the_same_result(self):
        today = {"AAA": setup_day(1000)}
        self.crash_at(591, today)
        self.clock.sleep(75)
        self.run_quietly(self.trader())
        want, = self.expected(today)
        got, = self.rows("trades.csv")
        self.assertEqual((got["exit"], got["out"]), (str(want["exit"]), want["out"]))
        self.assertEqual(len(self.said("TRADE OPENED")), 1)

    def test_trades_again_after_an_early_restart(self):
        today = {"AAA": setup_day(1000)}
        self.crash_at(565, today)
        self.clock.sleep(130)
        self.run_quietly(self.trader())
        self.assertEqual(self.rows("trades.csv")[0]["in"], self.expected(today)[0]["in"])

    def test_late_start_still_works(self):
        today = {"AAA": setup_day(1000)}
        trader = self.start(today, at="09:22", login_at=None)
        login.save(self.cfg, "good", str(TODAY))
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["in"], self.expected(today)[0]["in"])

    def test_signal_missed_while_offline_is_not_traded(self):
        trader = self.start({"AAA": setup_day(1000)})
        self.market.down = (587, 590)
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv"), [])
        self.assertEqual(len(self.said("PRICE DATA LOST")), 1)

    def test_open_trade_survives_lost_prices(self):
        today = {"AAA": setup_day(1000)}
        trader = self.start(today)
        self.market.down = (590, 600)
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["exit"], str(self.expected(today)[0]["exit"]))
        self.assertIn("AAA is still open", self.said("PRICE DATA LOST")[0])

    def test_emergency_stop(self):
        trader = self.start({"AAA": setup_day(1000)})
        stop = self.cfg.data.data_dir / "run" / f"{TODAY}.stop"
        self.clock.events.append((591, stop.touch))
        self.run_quietly(trader)
        self.assertEqual(self.rows("trades.csv")[0]["reason"], "emergency stop")
        self.assertEqual(len(self.said("EMERGENCY STOP")), 1)

    def test_finished_day_does_not_run_twice(self):
        self.run_quietly(self.start({"AAA": setup_day(1000)}))
        n = len(self.tg.sent)
        self.run_quietly(self.trader())
        self.assertEqual(len(self.tg.sent), n)

    def test_excel_keeps_notes(self):
        try:
            from openpyxl import load_workbook
        except ImportError:
            self.skipTest("openpyxl is not installed")
        self.run_quietly(self.start({"AAA": setup_day(1000)}))
        base = self.cfg.data.data_dir / "ledger"
        t, = self.rows("trades.csv")
        ledger.write(base / "notes.csv", ledger.NOTES, [
            {"date": t["date"], "symbol": "AAA", "in": t["in"], "note": "good entry"}])
        book = load_workbook(ledger.workbook(self.cfg))
        self.assertEqual(book.sheetnames, ["Summary", "Daily", "Shortlist", "Trades"])
        self.assertEqual([c.value for c in book["Trades"][2]][-1], "good entry")
        self.assertEqual(book["Summary"]["A2"].value, "paper")

    def test_live_mode_is_refused(self):
        old, sys.argv = sys.argv, ["trade.py", "--live"]
        try:
            with self.assertRaises(SystemExit):
                trade.main()
        finally:
            sys.argv = old


class TelegramSending(unittest.TestCase):
    def test_retries_in_order_and_sends_files(self):
        got, fail = [], [500, 429]

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                code = fail.pop() if fail else 200
                if code == 200:
                    got.append((self.path, body))
                self.send_response(code)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stdout(io.StringIO()) as out:
            path = Path(d, "trades.csv")
            path.write_text("a,b\n1,2\n")
            tg = Telegram("SECRET", 42, "paper", f"http://127.0.0.1:{server.server_port}", wait=0.01)
            tg.send("first")
            tg.send("second")
            tg.send_file(path)
            self.assertTrue(tg.flush(10))
        self.assertEqual([p for p, _ in got], [
            "/botSECRET/sendMessage", "/botSECRET/sendMessage", "/botSECRET/sendDocument"])
        self.assertEqual(json.loads(got[0][1]), {"chat_id": "42", "text": "[PAPER] first"})
        self.assertIn(b'filename="trades.csv"', got[2][1])
        self.assertIn(b"1,2", got[2][1])
        self.assertNotIn("SECRET", out.getvalue())


class LiveShortlist(unittest.TestCase):
    def test_picks_current_month_and_keeps_old_ones(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = settings.load()
            cfg.strategy.leg_start = "today"        # the invented days hold a whole move
            cfg.data.data_dir, cfg.data.bhavcopy_dir = Path(d, "data"), str(Path(d, "b"))
            Path(d, "b").mkdir()
            rows = [["TradDt", "TckrSymb", "SctySrs", "HghPric", "LwPric", "ClsPric", "TtlTrfVal"]]
            day = date(2025, 9, 1)
            while day < date(2026, 1, 1):
                if day.weekday() < 5:
                    rows.append([day, "AAA", "EQ", 1030, 1000, 1010, 900])
                day += timedelta(days=1)
            with open(Path(d, "b", "x.csv"), "w", newline="") as f:
                csv.writer(f).writerows(rows)
            with contextlib.redirect_stdout(io.StringIO()):
                shortlist.build_live(cfg, "2025-12")
                shortlist.build_live(cfg, "2026-01")
                with self.assertRaises(SystemExit):
                    shortlist.build_live(cfg, "2026-02")
            picks = settings.read_picks(cfg.data.data_dir / "live_shortlist.csv")
        self.assertEqual(picks, {"2025-12": ["AAA"], "2026-01": ["AAA"]})


if __name__ == "__main__":
    unittest.main()
