"""The VM jobs against a simulated bucket, Kite and Telegram. Nothing leaves this PC."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import backtest_job
import cloud
import login
import settings
import trade
from test_paper import TODAY, FakeTelegram, Market, SimClock
from test_pipeline import FakeKite, setup_day

SATURDAY = datetime(2026, 1, 17, 10, 0, tzinfo=login.IST)


class Bucket:
    """Stands in for cloud._open. Lists two files per page."""

    def __init__(self):
        self.files = {}                                       # (bucket, name) -> bytes
        self.reads = []

    def open(self, url, body=None, headers=None):
        u = urllib.parse.urlsplit(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        parts = u.path.split("/")
        bucket = parts[parts.index("b") + 1]
        if body is not None:
            self.files[bucket, q["name"]] = body
            return io.BytesIO(b"{}")
        if q.get("alt") == "media":
            name = urllib.parse.unquote(parts[-1])
            if (bucket, name) not in self.files:
                raise urllib.error.HTTPError(url, 404, "missing", {}, io.BytesIO())
            self.reads.append(name)
            return io.BytesIO(self.files[bucket, name])
        names = sorted(n for b, n in self.files if b == bucket and n.startswith(q.get("prefix", "")))
        at = int(q.get("pageToken") or 0)
        reply = {"items": [{"name": n, "size": str(len(self.files[bucket, n]))}
                           for n in names[at:at + 2]]}
        if at + 2 < len(names):
            reply["nextPageToken"] = str(at + 2)
        return io.BytesIO(json.dumps(reply).encode())

    def add_bhavcopies(self, first, last):
        d = first
        while d <= last:
            if d.weekday() < 5:
                self.files["bhav", f"daily/{d.year}/cm{d:%d%b%Y}bhav.csv".replace(
                    f"{d:%b}", f"{d:%b}".upper())] = (
                    "TradDt,TckrSymb,SctySrs,HghPric,LwPric,ClsPric,TtlTrfVal\n"
                    f"{d},AAA,EQ,1030,1000,1010,900\n").encode()
            d += timedelta(days=1)


class Vm(unittest.TestCase):
    def setUp(self):
        self.bucket, self.tg = Bucket(), FakeTelegram()
        env = {"GCP_PROJECT": "p", "GCS_BUCKET": "ledger", "BHAVCOPY_BUCKET": "bhav",
               "BHAVCOPY_PREFIX": "daily/", "PAPER_TRADING": "true"}
        for patch in (mock.patch.dict(os.environ, env), mock.patch.object(cloud, "_open", self.bucket.open)):
            patch.start()
            self.addCleanup(patch.stop)
        self.cfg = self.new_disk()

    def new_disk(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = settings.load()
        cfg.strategy.leg_start = "today"        # the invented days hold a whole move
        cfg.data.data_dir = Path(tmp.name)
        cfg.data.years, cfg.data.end_month, cfg.validation.holdout_months = 1, "2025-12", 3
        return cfg

    def job(self, cfg=None, final=False, kite=None):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(sys, "__stdout__", io.StringIO()):
            return backtest_job.run(cfg or self.cfg, self.tg, SATURDAY, final, kite)

    def test_downloads_reports_and_reuses_candles(self):
        self.bucket.add_bhavcopies(date(2024, 6, 3), date(2025, 12, 31))
        login.save(self.cfg, "good", "2026-01-17")
        kite = FakeKite()
        self.assertTrue(self.job(kite=kite), self.tg.sent)
        self.assertEqual(kite.calls, 13)
        self.assertIn("DEVELOPMENT: 9 months", self.tg.sent[-1])
        self.assertNotIn("HELD BACK", self.tg.sent[-1])
        self.assertIn("trades.csv", self.tg.files)
        saved = [n for b, n in self.bucket.files if b == "ledger"]
        self.assertEqual(sum(n.startswith("minute/AAA/") for n in saved), 13)
        self.assertEqual(sum(n.startswith("backtest/") for n in saved), 2)
        self.assertFalse(any("JUN2024" in n for n in self.bucket.reads))    # before the period

        fresh = self.new_disk()                               # new VM, no login: uses the bucket
        self.assertTrue(self.job(fresh), self.tg.sent)
        self.assertIn("DEVELOPMENT: 9 months", self.tg.sent[-1])

        self.assertTrue(self.job(final=True), self.tg.sent)
        self.assertIn("HELD BACK: 3 months", self.tg.sent[-1])
        self.assertFalse(self.job(self.new_disk(), final=True))    # remembered on another disk
        self.assertIn("already used", self.tg.sent[-1])

    def test_unreadable_files_are_explained(self):
        self.bucket.files["bhav", "daily/all.csv"] = b"Ticker,Px\nAAA,1\n"
        self.assertFalse(self.job())
        self.assertIn("TICKER, PX", self.tg.sent[-1])

    def test_never_during_trading_hours(self):
        def at(day, hour):
            return datetime(2026, 1, day, hour, 30, tzinfo=login.IST)
        self.assertTrue(backtest_job.blocked(at(16, 9)))
        self.assertFalse(backtest_job.blocked(at(16, 18)))
        self.assertFalse(backtest_job.blocked(at(17, 9)))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "false"}):
            self.assertFalse(backtest_job.blocked(at(16, 9)))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "false", "RECORD_TICKS": "true"}):
            self.assertTrue(backtest_job.blocked(at(16, 9)))
        with self.assertRaises(SystemExit):
            backtest_job.check(self.cfg, at(16, 9), False, True)

    def paper(self):
        clock = SimClock("08:20")
        clock.events.append((526, lambda: login.save(self.cfg, "good", str(TODAY))))
        market = Market(clock, {"AAA": setup_day(1000)})
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            trade.Trader(self.cfg, market, self.tg, clock).run()

    def test_paper_builds_the_monthly_shortlist_itself(self):
        self.bucket.add_bhavcopies(date(2025, 9, 1), date(2025, 12, 31))
        self.paper()
        self.assertEqual(self.tg.sent[0], "New shortlist for 2026-01: AAA")
        self.assertIn(b"2026-01,1,AAA", self.bucket.files["ledger", "live_shortlist.csv"])
        self.assertTrue(any("PROFIT BOOKED" in m for m in self.tg.sent))
        self.assertIn(("ledger", "ledger/trades.csv"), self.bucket.files)

    def test_incomplete_last_month_means_no_trading(self):
        self.bucket.add_bhavcopies(date(2025, 9, 1), date(2025, 12, 23))
        self.paper()
        self.assertIn("Newest day found: 2025-12-23", self.tg.sent[0])
        self.assertIn("NOT TRADING TODAY: no shortlist", self.tg.sent[1])


if __name__ == "__main__":
    unittest.main()
