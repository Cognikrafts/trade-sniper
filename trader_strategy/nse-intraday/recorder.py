"""Records live Kite prices for this month's stocks, for later order-flow tests.

    python recorder.py        run one trading day (start it before 9:15)

Kite doesn't sell this data for past days, so a missed day cannot be recovered.
It runs apart from trade.py: a problem here never affects paper trading. It only
reads prices and has no order code.
"""
import csv
import gzip
import io
import json
import os
import signal
import ssl
import struct
import time
import traceback
import urllib.parse
from collections import Counter

import cloud
import login
import net
import settings
import shortlist
import telegram
from kite_data import Kite, KiteError
from orderflow import FIELDS, OPEN, day_files, minute_of, tick_folder
from trade import CLOSED_CHECK, Clock

URL = "wss://ws.kite.trade"
SILENCE = 15                                                  # Kite sends a heartbeat every few seconds


class FeedError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class Feed:
    """One connection to Kite's price stream."""

    def __init__(self, key, token, instruments, url=URL):
        import websocket                                      # only this class needs the package
        query = urllib.parse.urlencode({"api_key": key, "access_token": token})
        place = urllib.parse.urlsplit(url)
        secure = place.scheme == "wss"
        try:                                                  # connect here, so IPv4 is tried first
            sock = net.connect((place.hostname, place.port or 443), SILENCE)
            if secure:
                sock = ssl.create_default_context().wrap_socket(sock, server_hostname=place.hostname)
            self.ws = websocket.create_connection(f"{url}?{query}", timeout=SILENCE, socket=sock,
                                                  header=["X-Kite-Version: 3"])
            self.ws.send(json.dumps({"a": "subscribe", "v": instruments}))
            self.ws.send(json.dumps({"a": "mode", "v": ["full", instruments]}))
        except Exception as e:                                # the address holds the login: hide it
            raise FeedError(type(e).__name__, getattr(e, "status_code", None)) from None

    def receive(self):
        """The next message, or b"" for anything that isn't prices."""
        try:
            message = self.ws.recv()
        except Exception as e:
            raise FeedError(type(e).__name__) from None
        if isinstance(message, bytes):
            return message
        if not message:
            raise FeedError("connection closed")
        try:
            reply = json.loads(message)
        except ValueError:
            return b""
        if reply.get("type") == "error":
            print(f"Kite says: {reply.get('data')}", flush=True)
        return b""

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def parse(message):
    """Yield (instrument token, trade time, row without time and symbol) for each full packet."""
    if len(message) < 4:                                      # heartbeat
        return
    count, at = struct.unpack_from(">H", message)[0], 2
    for _ in range(count):
        size = struct.unpack_from(">H", message, at)[0]
        p, at = message[at + 2:at + 2 + size], at + 2 + size
        if len(p) != 184:
            continue
        x = struct.unpack_from(">16I", p)
        depth = []
        for i in range(10):                                   # 5 bids, then 5 asks
            qty, price, orders = struct.unpack_from(">IIH", p, 64 + 12 * i)
            depth += [price / 100, qty, orders]
        yield x[0], x[11], [x[15], x[11], x[1] / 100, x[2], x[4], x[5], x[6], *depth]


class Recorder:
    def __init__(self, cfg, kite, tg, clock=None, connect=Feed):
        self.cfg, self.kite, self.tg, self.connect = cfg, kite, tg, connect
        self.clock = clock or Clock()
        self.day = f"{self.clock.now():%Y-%m-%d}"
        self.folder = tick_folder(cfg)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.with_trader = os.environ.get("PAPER_TRADING") == "true"
        self.path, self.buffer, self.buffer_minute = None, [], None
        self.rows, self.gaps = Counter(), []                  # gaps = seconds lost, each time
        self.names = {}
        self.last_row = None                                  # when today's last price arrived
        self.opened = self.old_prices = self.alerted = self.login_told = False

    def minute(self):
        now = self.clock.now()
        return now.hour * 60 + now.minute

    # -- the day ------------------------------------------------------------- #
    def run(self):
        end = self.cfg.recorder.stop_time
        if self.clock.now().weekday() >= 5 or self.minute() >= end:
            print("Nothing to record: weekend, or the market has closed.", flush=True)
            return
        self._upload()                                        # anything left from an earlier day
        picks = self._picks()
        if not picks:
            return self.tg.send(f"NOT RECORDING TODAY: no shortlist for {self.day[:7]}.")
        if not self._wait_for_login() or not self._find(picks):
            return self.tg.send("NOT RECORDING TODAY: no working Kite login.")
        try:
            traded = self._follow(end)
        finally:
            self._flush()
        if not traded:
            return self.tg.send("Market looks closed today (no trades by 09:20). Nothing recorded.")
        self._upload()
        self._summary()

    def _picks(self):
        """With paper trading on, trade.py picks the month's stocks, so wait for it."""
        month, path = self.day[:7], self.cfg.data.data_dir / "live_shortlist.csv"
        if not self.with_trader:
            return shortlist.for_month(self.cfg, month, self.tg)
        while True:
            picks = settings.read_picks(path).get(month) if path.exists() else None
            if picks or self.minute() >= OPEN:
                return picks
            self.clock.sleep(5)

    def _wait_for_login(self, old=None):
        """Wait for a login other than `old`. A late one still records the rest of the day."""
        now = self.minute()
        reminders = [] if self.with_trader or old else sorted(
            {max(m, now) for m in self.cfg.daily.login_reminders})
        while self.minute() < self.cfg.recorder.stop_time:
            token = login.read(self.cfg, self.day)
            if token and token != old:
                self.kite.token = token
                return True
            if reminders and self.minute() >= reminders[0]:
                reminders = [x for x in reminders if x > self.minute()]
                self.tg.send("Please log in to Kite for today, before 09:15. "
                             "Prices are only recorded after you log in.")
            self.clock.sleep(5)
        return False

    def _find(self, picks):
        while self.minute() < self.cfg.recorder.stop_time:
            try:
                known = self.kite.instruments()
            except KiteError as e:
                print(f"Stock list not available: {e}", flush=True)
                if e.status == 403:
                    self._login_ended()
                    if not self._wait_for_login(self.kite.token):
                        return False
                else:
                    self.clock.sleep(30)
                continue
            self.names = {int(known[s]): s for s in picks if s in known}
            missing = [s for s in picks if s not in known]
            if missing:
                self.tg.send(f"Not on Kite, so not recorded: {', '.join(missing)}")
            return bool(self.names)
        return False

    def _login_ended(self):
        if not self.login_told:
            self.login_told = True
            self.tg.send("KITE REFUSED THE LOGIN. Please log in again to keep recording.")

    # -- prices -------------------------------------------------------------- #
    def _follow(self, end):
        """Record until `end`, reconnecting as needed. False if the market never opened."""
        delay = 1
        while self.minute() < end:
            feed, before = None, sum(self.rows.values())
            try:
                feed = self.connect(self.kite.key, self.kite.token, list(self.names))
                self.connected = self.clock.now()
                while self.minute() < end:
                    self._take(feed.receive())
                    if not self.opened and self.old_prices and self.minute() >= CLOSED_CHECK:
                        return False
                    self._check_silence(reconnect=True)
            except FeedError as e:
                print(f"Price stream: {e}", flush=True)
                if e.status == 403:
                    self._login_ended()
                    if not self._wait_for_login(self.kite.token):
                        break
                    self.login_told = False
            finally:
                if feed:
                    feed.close()
            if self.minute() >= end:
                break
            self._flush()
            self._check_silence()
            delay = 1 if sum(self.rows.values()) > before else min(delay * 2, 30)
            self.clock.sleep(delay)
        return self.opened

    def _take(self, message):
        now = self.clock.now()
        for token, traded, values in parse(message):
            name = self.names.get(token)
            if not name:
                continue
            if time.strftime("%Y-%m-%d", time.gmtime(traded + 19800)) != self.day:
                self.old_prices = True                        # last price of an earlier day
                continue
            if minute_of(traded) >= self.cfg.recorder.stop_time:
                continue
            if minute_of(traded) >= OPEN:
                self._resumed(now)
                self.opened = True
            self.last_row = now
            self.rows[name] += 1
            self.buffer.append([int(now.timestamp() * 1000), name, *values])
        if self.buffer_minute != self.minute():
            self._flush()
            self.buffer_minute = self.minute()

    def _quiet(self, since):
        """Seconds without prices, counted only while the market is open."""
        now = self.clock.now()
        start = now.replace(hour=OPEN // 60, minute=OPEN % 60, second=0, microsecond=0)
        return (now - max(since or start, start)).total_seconds()

    def _resumed(self, now):
        lost = self._quiet(self.last_row)
        if lost > SILENCE:
            self.gaps.append(lost)
        if self.alerted:
            self.alerted = False
            self.tg.send(f"RECORDING RESUMED after {lost:.0f} seconds.")

    def _check_silence(self, reconnect=False):
        limit = self.cfg.recorder.alert_seconds
        if self._quiet(self.last_row) <= limit:
            return
        if not self.alerted and (self.opened or self.minute() >= CLOSED_CHECK):
            self.alerted = True
            self.tg.send(f"RECORDING INTERRUPTED: no prices for {limit} seconds. Still trying.")
        if reconnect and self._quiet(self.connected) > limit:
            raise FeedError("no prices, reconnecting")

    # -- files ---------------------------------------------------------------- #
    def _flush(self):
        """Add the buffered minute as one complete gzip block, so a crash loses little."""
        if not self.buffer:
            return
        rows, self.buffer = self.buffer, []                   # first, so nothing is saved twice
        text = io.StringIO()
        w = csv.writer(text, lineterminator="\n")
        if self.path is None:                                 # a new file for every start
            used = [int(p.name.split(".")[1]) for p in day_files(self.cfg, self.day)]
            self.path = self.folder / f"{self.day}.{max(used, default=0) + 1}.csv.gz"
            w.writerow(FIELDS)
        w.writerows(rows)
        with open(self.path, "ab") as f:
            f.write(gzip.compress(text.getvalue().encode()))
            f.flush()
            os.fsync(f.fileno())

    def _upload(self):
        """Copy every recording that the bucket doesn't have in full."""
        if not cloud.enabled():
            return
        try:
            saved = dict(cloud.list_files("ticks/"))
            for path in sorted(self.folder.glob("*.csv.gz")):
                if saved.get(f"ticks/{path.name}") != path.stat().st_size:
                    cloud.upload(path, f"ticks/{path.name}")
        except Exception as e:
            print(f"Upload failed: {e}", flush=True)
            self.tg.send("WARNING: recordings could not be copied to the bucket. They are safe on "
                         "the VM and are copied at the next start.")

    def _summary(self):
        silent = [s for s in self.names.values() if not self.rows[s]]
        size = sum(p.stat().st_size for p in day_files(self.cfg, self.day)) / 1e6
        self.tg.send(f"RECORDED {self.day}\n{len(self.names) - len(silent)} stocks, "
                     f"{sum(self.rows.values()):,} price updates, {size:.1f} MB\n"
                     f"Interruptions: {len(self.gaps)} ({sum(self.gaps):.0f} seconds lost)"
                     + (f"\nNo prices for: {', '.join(silent)}" if silent else ""))


def main():
    cfg = settings.load()
    try:
        import websocket  # noqa: F401
    except ImportError:
        raise SystemExit("Run this first: python -m pip install -r requirements.txt")

    def stopped(*_):
        raise SystemExit("Stopped. Prices recorded so far are saved.")

    signal.signal(signal.SIGTERM, stopped)
    signal.signal(signal.SIGINT, stopped)
    tg = telegram.connect("recorder")
    try:
        key = cloud.secret("kite-api-key", "KITE_API_KEY")
        if not key:
            raise SystemExit("Set KITE_API_KEY first.")
        Recorder(cfg, Kite(key), tg).run()
        tg.flush(60)
    except (Exception, KiteError) as e:
        traceback.print_exc()
        tg.send(f"RECORDER ERROR ({type(e).__name__}). On the VM it restarts by itself.")
        tg.flush(30)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
