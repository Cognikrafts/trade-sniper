"""Price recording and order flow, with a simulated price stream. Nothing leaves this PC."""
import base64
import contextlib
import gzip
import hashlib
import importlib.util
import io
import os
import socket
import struct
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import cloud
import login
import net
import orderflow
import recorder
import settings
import shortlist
from orderflow import FlowBar, absorbed, buyers_took_over, effort_result
from test_paper import TODAY, FakeTelegram, SimClock

TOKEN = 408065


def packet(when, price, volume, token=TOKEN, bid=99.95, ask=100.05, traded=None):
    head = struct.pack(">16I", token, round(price * 100), 5, 0, volume, 700, 800, 0, 0, 0, 0,
                       int((traded or when).timestamp()), 0, 0, 0, int(when.timestamp()))
    depth = b"".join(struct.pack(">IIHxx", 10 + i, round((bid - i * 0.05) * 100), 1) for i in range(5))
    depth += b"".join(struct.pack(">IIHxx", 20 + i, round((ask + i * 0.05) * 100), 2) for i in range(5))
    return head + depth


def message(*packets):
    return struct.pack(">H", len(packets)) + b"".join(struct.pack(">H", len(p)) + p for p in packets)


class FakeFeed:
    """One update every 5 seconds. Trades swing between the bid and the ask."""
    clock = None
    down = (0, 0)                                             # minutes when nothing connects
    silent = (0, 0)                                           # minutes with heartbeats only
    good = "good"
    holiday = False
    crash_at = None

    def __init__(self, key, token, instruments):
        if token != self.good:
            raise recorder.FeedError("WebSocketBadStatusException", 403)
        if self.down[0] <= self.now() < self.down[1]:
            raise recorder.FeedError("ConnectionRefusedError")
        assert instruments == [TOKEN]

    @classmethod
    def now(cls):
        t = cls.clock.now()
        return t.hour * 60 + t.minute

    def receive(self):
        self.clock.sleep(5)
        t, m = self.clock.now(), self.now()
        if self.crash_at == m:
            type(self).crash_at = None
            raise RuntimeError("crash")
        if self.down[0] <= m < self.down[1]:
            raise recorder.FeedError("connection closed")
        if self.silent[0] <= m < self.silent[1]:
            return b"\x00"
        if self.holiday or m < 548:
            return message(packet(t, 100, 5000, traded=t - timedelta(days=1)))
        if m < 555:                                           # the opening auction
            return message(packet(t, 100, 1000, traded=t.replace(hour=9, minute=7)))
        n = (t.hour * 3600 + t.minute * 60 + t.second - 33300) // 5
        return message(packet(t, 100.05 if n % 2 else 99.95, 1000 + 10 * (n + 1)))

    def close(self):
        pass


class FakeKite:
    key, token = "k", None

    def instruments(self):
        return {"AAA": str(TOKEN)}


class Recording(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = settings.load()
        self.cfg.data.data_dir = Path(tmp.name)
        self.cfg.recorder.stop_time = 600                     # a short day, 10:00
        self.tg = FakeTelegram()
        shortlist.write_picks(self.cfg.data.data_dir / "live_shortlist.csv", {"2026-01": ["AAA"]})

    def record(self, at="08:40", login_at=526, clock=None, **feed):
        self.clock = clock or SimClock(at)
        if login_at:
            self.clock.events.append((login_at, lambda: login.save(self.cfg, "good", str(TODAY))))
        self.feed = type("F", (FakeFeed,), {"clock": self.clock, **feed})
        return self.again()

    def again(self):
        with contextlib.redirect_stdout(io.StringIO()):
            r = recorder.Recorder(self.cfg, FakeKite(), self.tg, self.clock, self.feed)
            r.run()
        return r

    def bars(self):
        found = orderflow.ticks(orderflow.day_files(self.cfg, str(TODAY)))
        return orderflow.flow_bars(found, self.cfg.orderflow)["AAA"]

    def test_full_day(self):
        self.record()
        self.assertIn("1 stocks", self.tg.sent[-1])
        self.assertIn("Interruptions: 0", self.tg.sent[-1])
        bars = self.bars()
        self.assertEqual([b.m for b in bars], list(range(555, 600, 5)))
        self.assertFalse(any(b.partial for b in bars))
        self.assertEqual(bars[1].v, 600)                      # 60 updates of 10 shares
        self.assertEqual((bars[1].delta, bars[1].unknown), (0, 0))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            orderflow.report(self.cfg, str(TODAY))
        self.assertRegex(out.getvalue(), r"AAA +9 +0 +0% +\+0%")

    def test_disconnect_is_counted_and_marks_candles(self):
        r = self.record(down=(568, 572))                      # 09:28 to 09:32
        self.assertTrue(any("INTERRUPTED" in x for x in self.tg.sent))
        self.assertTrue(any("RESUMED" in x for x in self.tg.sent))
        self.assertEqual(len(r.gaps), 1)
        self.assertEqual([b.m for b in self.bars() if b.partial], [565, 570])

    def test_reconnects_when_only_heartbeats_arrive(self):
        self.record(silent=(570, 574))
        self.assertEqual(sum("INTERRUPTED" in x for x in self.tg.sent), 1)
        self.assertIn("Interruptions: 1", self.tg.sent[-1])

    def test_crash_keeps_earlier_minutes_and_starts_a_new_file(self):
        with self.assertRaises(RuntimeError):
            self.record(crash_at=570)
        self.again()
        self.assertEqual(len(orderflow.day_files(self.cfg, str(TODAY))), 2)
        self.assertEqual(self.bars()[-1].m, 595)
        self.assertEqual(self.bars()[0].v, 600)

    def test_damaged_file_gives_the_rows_before_the_damage(self):
        self.record()
        path = orderflow.day_files(self.cfg, str(TODAY))[0]
        whole = len(list(orderflow.read_rows(path)))
        path.write_bytes(path.read_bytes()[:-40])
        self.assertTrue(whole - 20 < len(list(orderflow.read_rows(path))) < whole)

    def test_holiday(self):
        self.record(holiday=True)
        self.assertIn("Market looks closed", self.tg.sent[-1])
        self.assertEqual(orderflow.day_files(self.cfg, str(TODAY)), [])

    def test_late_login_still_records(self):
        self.record(login_at=575)
        self.assertEqual(sum("Please log in" in x for x in self.tg.sent), 2)
        self.assertEqual([b.m for b in self.bars()][-1], 595)
        self.assertTrue(self.bars()[0].partial)

    def test_new_login_after_refusal(self):
        clock = SimClock("08:40")
        clock.events.append((520, lambda: login.save(self.cfg, "stale", str(TODAY))))
        self.record(clock=clock, login_at=550)
        self.assertEqual(sum("REFUSED" in x for x in self.tg.sent), 1)
        self.assertIn("RECORDED", self.tg.sent[-1])

    def test_no_login(self):
        self.record(login_at=None)
        self.assertIn("no working Kite login", self.tg.sent[-1])

    def test_waits_for_the_trader_to_pick_stocks(self):
        path = self.cfg.data.data_dir / "live_shortlist.csv"
        path.unlink()
        clock = SimClock("08:20")
        clock.events.append((530, lambda: shortlist.write_picks(path, {"2026-01": ["AAA"]})))
        with mock.patch.dict(os.environ, {"PAPER_TRADING": "true"}):
            self.record(clock=clock)
        self.assertEqual(len(self.tg.sent), 1)                # trade.py sends the reminders
        self.assertIn("RECORDED", self.tg.sent[0])

    def test_uploads_only_what_the_bucket_lacks(self):
        folder = orderflow.tick_folder(self.cfg)
        folder.mkdir()
        for day in ("2026-01-13", "2026-01-14"):
            (folder / f"{day}.1.csv.gz").write_bytes(gzip.compress(b"x"))
        size = (folder / "2026-01-13.1.csv.gz").stat().st_size
        with mock.patch.dict(os.environ, {"GCP_PROJECT": "p"}), \
                mock.patch.object(cloud, "download", return_value=False), \
                mock.patch.object(cloud, "list_files",
                                  return_value=[("ticks/2026-01-13.1.csv.gz", size)]), \
                mock.patch.object(cloud, "upload") as upload:
            self.record()
        names = {c.args[1] for c in upload.call_args_list}
        self.assertEqual(names, {"ticks/2026-01-14.1.csv.gz", "ticks/2026-01-15.1.csv.gz"})


class Flow(unittest.TestCase):
    def setUp(self):
        cfg = settings.load()
        self.s, self.f = cfg.strategy, cfg.orderflow

    def candle(self, low_side=-1):
        """Falls from 101 to 100 on heavy trade at the low, then closes at 101.2."""
        b = FlowBar(570, 0.1)
        for price, size, side in ((101, 100, 1), (100.5, 100, -1), (100, 600, low_side),
                                  (100.1, 200, low_side), (100.6, 100, 1), (101.2, 100, 1)):
            b.add(price, size, side)
        return b

    def test_absorption_needs_aggressive_sellers(self):
        self.assertTrue(absorbed(self.candle(), self.s, self.f))
        self.assertFalse(absorbed(self.candle(low_side=1), self.s, self.f))
        self.assertFalse(absorbed(self.candle(low_side=0), self.s, self.f))
        damaged = self.candle()
        damaged.partial = True
        self.assertFalse(absorbed(damaged, self.s, self.f))

    def test_mirror(self):
        b, m = self.candle(), self.candle().mirror()
        self.assertFalse(absorbed(m, self.s, self.f))
        self.assertEqual((m.h, m.l, m.delta, m.v), (-b.l, -b.h, -b.delta, b.v))
        self.assertEqual(m.mirror().fp, b.fp)

    def test_buyers_took_over(self):
        b = FlowBar(575, 0.1)
        for price, size, side in ((100, 10, -1), (100.1, 50, 1), (100.2, 60, 1)):
            b.add(price, size, side)
        self.assertTrue(buyers_took_over(b, 1000, self.f))
        self.assertFalse(buyers_took_over(b, 100_000, self.f))    # too small to matter
        self.assertFalse(buyers_took_over(b.mirror(), 1000, self.f))

    def test_effort_and_result(self):
        def bar(low, high, close, side):
            b = FlowBar(0, 0.1)
            for p in (low, high, close):
                b.add(p, 10, side)
            return b
        prev = bar(100, 101, 100.5, 1)
        self.assertEqual(effort_result(bar(100, 103, 102.5, 1), prev, 100, 102, False), ("trail", True))
        self.assertEqual(effort_result(bar(100, 102, 101, 1), prev, 100, 102, False), ("breakeven", False))
        self.assertEqual(effort_result(bar(99, 101, 99.5, 1), prev, 100, 102, False), ("exit", False))
        self.assertEqual(effort_result(bar(99, 101, 99.5, -1), prev, 100, 102, False), (None, False))

    def test_parse_reads_every_field(self):
        when = datetime(2026, 1, 15, 9, 30, tzinfo=login.IST)
        other = b"\x00" * 44                                  # a shorter packet is ignored
        (token, traded, row), = recorder.parse(message(other, packet(when, 1234.55, 999)))
        self.assertEqual((token, traded), (TOKEN, int(when.timestamp())))
        named = dict(zip(orderflow.FIELDS[2:], row))
        self.assertEqual(len(row), len(orderflow.FIELDS) - 2)
        self.assertEqual((named["price"], named["last_qty"], named["volume"]), (1234.55, 5, 999))
        self.assertEqual((named["total_buy_qty"], named["total_sell_qty"]), (700, 800))
        self.assertEqual((named["bid1_price"], named["bid1_qty"], named["bid1_orders"]), (99.95, 10, 1))
        self.assertEqual((named["ask5_price"], named["ask5_qty"], named["ask5_orders"]), (100.25, 24, 2))
        self.assertEqual(list(recorder.parse(b"\x00")), [])


class Network(unittest.TestCase):
    def test_ipv4_is_tried_first_and_ipv6_still_works(self):
        found = [(socket.AF_INET6, 1, 6, "", ("::1", 443, 0, 0)),
                 (socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))]
        for refuse, tried in (((), ["127.0.0.1"]), (("127.0.0.1",), ["127.0.0.1", "::1"])):
            seen = []

            def connect(where):
                seen.append(where[0])
                if where[0] in refuse:
                    raise TimeoutError("no answer")

            with mock.patch.object(net.socket, "getaddrinfo", return_value=found), \
                    mock.patch.object(net.socket, "socket") as sock:
                sock.return_value.connect.side_effect = connect
                net.connect(("example.test", 443), 5)
            self.assertEqual(seen, tried)


@unittest.skipUnless(importlib.util.find_spec("websocket"), "websocket-client is not installed")
class RealConnection(unittest.TestCase):
    """The real client against a tiny WebSocket server on this PC."""

    def serve(self, status):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        self.got = []

        def work():
            conn, _ = server.accept()
            with conn, conn.makefile("rb") as f:
                lines = []
                while (line := f.readline().strip()):
                    lines.append(line.decode())
                self.got.append(lines)
                if status != 101:
                    conn.sendall(f"HTTP/1.1 {status} No\r\nContent-Length: 0\r\n\r\n".encode())
                    return
                key = next(x.split(": ")[1] for x in lines if x.startswith("Sec-WebSocket-Key"))
                accept = base64.b64encode(hashlib.sha1(
                    (key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                conn.sendall(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                              f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n\r\n").encode())
                for _ in range(2):
                    size = f.read(2)[1] & 127
                    if size == 126:
                        size = struct.unpack(">H", f.read(2))[0]
                    mask = f.read(4)
                    self.got.append(bytes(b ^ mask[i % 4] for i, b in enumerate(f.read(size))).decode())
                when = datetime(2026, 1, 15, 9, 30, tzinfo=login.IST)
                for kind, body in ((2, b"\x00"), (1, b'{"type":"message","data":"hi"}'),
                                   (2, message(packet(when, 100, 1)))):
                    size = bytes([len(body)]) if len(body) < 126 else b"\x7e" + struct.pack(">H", len(body))
                    conn.sendall(bytes([128 | kind]) + size + body)

        self.thread = threading.Thread(target=work, daemon=True)
        self.thread.start()
        return f"ws://127.0.0.1:{server.getsockname()[1]}"

    def test_subscribes_and_receives(self):
        feed = recorder.Feed("key", "secret", [TOKEN], self.serve(101))
        found = [list(recorder.parse(feed.receive())) for _ in range(3)]
        self.assertEqual([len(x) for x in found], [0, 0, 1])
        with self.assertRaises(recorder.FeedError):
            feed.receive()                                    # the server hung up
        feed.close()
        self.thread.join(5)
        self.assertIn("api_key=key&access_token=secret", self.got[0][0])
        self.assertIn("X-Kite-Version: 3", self.got[0])
        self.assertEqual(self.got[1:], ['{"a": "subscribe", "v": [408065]}',
                                        '{"a": "mode", "v": ["full", [408065]]}'])

    def test_refused_login_does_not_show_the_token(self):
        with self.assertRaises(recorder.FeedError) as caught:
            recorder.Feed("key", "secret", [TOKEN], self.serve(403))
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn("secret", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
