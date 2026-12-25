"""Step 2: log in to Kite yourself, then download minute candles for the shortlist.

    python kite_data.py --plan     show how many requests are needed, no login
    python kite_data.py            log in and download (safe to stop and re-run)

Needs the KITE_API_KEY and KITE_API_SECRET environment variables. The access token
is kept in memory only. This script only reads data; it cannot place orders.
"""
import argparse
import calendar
import csv
import getpass
import gzip
import hashlib
import io
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

import cloud
import net
import settings

API = "https://api.kite.trade"
SPACING = 0.36            # seconds between requests; Kite allows 3 per second


class KiteError(SystemExit):
    """Ends a command-line script with a clear message; the trading program catches it."""

    def __init__(self, message, code=None):
        super().__init__(message)
        self.status = code


class Kite:
    def __init__(self, key, token=None):
        self.key, self.token, self.last = key, token, 0.0

    def request(self, path, form=None, tries=5, timeout=30):
        headers = {"X-Kite-Version": "3"}
        if self.token:
            headers["Authorization"] = f"token {self.key}:{self.token}"
        body = urllib.parse.urlencode(form).encode() if form else None
        for attempt in range(tries):
            time.sleep(max(0, self.last + SPACING - time.monotonic()))
            self.last = time.monotonic()
            try:
                req = urllib.request.Request(API + path, body, headers)
                with net.urlopen(req, timeout=timeout) as r:
                    return r.read()
            except urllib.error.HTTPError as e:
                if e.code != 429 and e.code < 500:
                    try:
                        message = json.loads(e.read()).get("message", "")
                    except ValueError:
                        message = ""
                    hint = " Log in to Kite again." if e.code == 403 else ""
                    raise KiteError(f"Kite refused the request ({e.code}): {message}{hint}", e.code)
                error = e
            except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
                error = e
            if attempt + 1 < tries:
                time.sleep(2 ** attempt)
        raise KiteError(f"Kite is not reachable: {error}")

    def login(self, secret, request_token):
        checksum = hashlib.sha256((self.key + request_token + secret).encode()).hexdigest()
        reply = self.request("/session/token", {
            "api_key": self.key, "request_token": request_token, "checksum": checksum})
        self.token = json.loads(reply)["data"]["access_token"]

    def instruments(self):
        """{symbol: instrument token} for NSE shares."""
        raw = self.request("/instruments/NSE")
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        return {r["tradingsymbol"]: r["instrument_token"]
                for r in csv.DictReader(io.StringIO(raw.decode()))
                if r["segment"] == "NSE" and r["instrument_type"] == "EQ"}

    def candles(self, token, month):
        y, m = map(int, month.split("-"))
        return self.candles_between(token, f"{month}-01", f"{month}-{calendar.monthrange(y, m)[1]}")

    def candles_between(self, token, first_day, last_day, tries=5):
        query = urllib.parse.urlencode({
            "from": f"{first_day} 00:00:00", "to": f"{last_day} 23:59:59"})
        reply = self.request(f"/instruments/historical/{token}/minute?{query}", tries=tries)
        return json.loads(reply)["data"]["candles"]

    def quotes(self, symbols):
        """{symbol: quote}. One quick try: the caller polls every second."""
        query = urllib.parse.urlencode([("i", f"NSE:{s}") for s in symbols])
        data = json.loads(self.request(f"/quote?{query}", tries=1, timeout=10))["data"]
        return {k.split(":", 1)[1]: v for k, v in data.items()}

    def check_login(self):
        self.request("/user/profile")


def sign_in():
    """Ask the user to log in through their own browser. Returns a logged-in Kite."""
    key = cloud.secret("kite-api-key", "KITE_API_KEY")
    secret = cloud.secret("kite-api-secret", "KITE_API_SECRET")
    if not key or not secret:
        raise SystemExit("Set KITE_API_KEY and KITE_API_SECRET first.")
    print("\n1. Open this link and log in:\n"
          f"   https://kite.zerodha.com/connect/login?v=3&api_key={urllib.parse.quote(key)}\n"
          "2. Copy the request_token value from the address you are sent to.")
    kite = Kite(key)
    kite.login(secret, getpass.getpass("3. Paste it here (hidden): ").strip())
    return kite


def needed(cfg):
    """(symbol, month) pairs not downloaded yet: each traded month and the one before it."""
    want = {(s, m) for month, symbols in settings.read_shortlist(cfg).items()
            for s in symbols for m in (settings.shift_month(month, -1), month)}
    return sorted(x for x in want if not settings.candle_file(cfg, *x).exists())


def restore(cfg):
    """On a new VM, fetch the candles that were downloaded earlier from the bucket."""
    if cloud.enabled():
        want = {f"{s}/{m}.csv" for s, m in needed(cfg)}
        if want:
            cloud.sync("minute/", cfg.data.data_dir / "minute", want.__contains__)


def save(path, candles):
    """Write to a temporary file first, so a stopped run never leaves half a month."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["ts", "open", "high", "low", "close", "volume"])
        w.writerows([c[0][:19], *c[1:6]] for c in candles)
    settings.replace(tmp, path)


def download(cfg, kite):
    todo = needed(cfg)
    tokens = kite.instruments()
    missing = sorted({s for s, _ in todo if s not in tokens})
    todo = [x for x in todo if x[0] in tokens]
    empty = []
    for i, (symbol, month) in enumerate(todo, 1):
        candles = kite.candles(tokens[symbol], month)
        path = settings.candle_file(cfg, symbol, month)
        save(path, candles)
        cloud.upload(path, f"minute/{symbol}/{month}.csv")
        if not candles:
            empty.append(f"{symbol} {month}")
        if i % 25 == 0 or i in (1, len(todo)):
            print(f"{i}/{len(todo)} downloaded", flush=True)
    if missing:
        print(f"WARNING: not on Kite now (delisted or renamed), so left out of the test: "
              f"{', '.join(missing)}")
    if empty:
        print(f"WARNING: Kite had no candles for {len(empty)} stock-months, "
              f"e.g. {', '.join(empty[:5])}")
    return missing, empty


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", action="store_true", help="only count the requests")
    args = ap.parse_args()
    cfg = settings.load()
    n = len(needed(cfg))
    print(f"{n} requests needed, at least {n * SPACING / 60:.1f} minutes at Kite's rate limit.")
    if args.plan or not n:
        return
    download(cfg, sign_in())


if __name__ == "__main__":
    main()
