"""Paper trading on live Kite prices. It cannot place real orders.

    python trade.py           run one trading day (start it before 9:15)
    python trade.py --stop    emergency stop: close the open trade, take no more today
"""
import argparse
import os
import pickle
import time
import traceback
from datetime import datetime, timedelta

import cloud
import ledger
import login
import settings
import shortlist
import telegram
from backtest import sessions
from engine import DayEngine, net_pnl
from kite_data import Kite, KiteError
from strategy import Candle, make_context

OPEN = 555                                                    # 09:15
CLOSED_CHECK = 560                                            # no trades by 09:20 = holiday


class Clock:
    def now(self):
        return datetime.now(login.IST)

    def sleep(self, seconds):
        time.sleep(seconds)


def rs(x):
    return f"Rs {x:,.2f}"


class Trader:
    def __init__(self, cfg, kite, tg, clock=None, mode="paper"):
        self.cfg, self.kite, self.tg, self.mode = cfg, kite, tg, mode
        self.clock = clock or Clock()
        self.day = f"{self.clock.now():%Y-%m-%d}"
        self.run_dir = cfg.data.data_dir / "run"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.run_dir / f"{mode}_{self.day}.state"
        self.done_file = self.run_dir / f"{mode}_{self.day}.done"
        self.engine = None
        self.tokens, self.rows = {}, []                       # rows = today's shortlist
        self.done = OPEN - 1                                  # last minute given to the engine
        self.partial = 0                                      # minute we joined halfway through
        self.bars, self.seen = {}, {}
        self.last_trade = ""                                  # newest trade time in any quote
        self.last_good = None
        self.failing = self.limit_told = self.login_told = False

    def minute(self):
        now = self.clock.now()
        return now.hour * 60 + now.minute

    # -- the day ------------------------------------------------------------- #
    def run(self):
        if self.done_file.exists() or self.clock.now().weekday() >= 5:
            print("Nothing to do: weekend, or today is already finished.", flush=True)
            return
        ledger.restore(self.cfg)
        self._load_state()
        if not self.engine and self.minute() >= self.cfg.session.entry_end:
            return self._no_trading("started after the entry window")
        if not self.engine and not shortlist.for_month(self.cfg, self.day[:7], self.tg):
            return self._no_trading(f"no shortlist for {self.day[:7]}")
        if not self._wait_for_login():
            if self.engine:
                return self._finish()
            return self._no_trading("no Kite login")
        if self.engine:
            self.tg.send("Restarted. Catching up on missed prices.")
        else:
            problem = self._prepare()
            if problem:
                return self._no_trading(problem)
        if self._watch():
            self._finish()
        else:
            self.tg.send("Market looks closed today (no trades by 09:20). Not trading.")
            self._mark_done()

    def _wait_for_login(self):
        d = self.cfg.daily
        deadline = self.cfg.session.flat_time if self.engine else d.login_deadline
        now = self.minute()                                   # one now if any were missed
        reminders = sorted({max(m, now) for m in d.login_reminders})
        while True:
            token = login.read(self.cfg, self.day)
            if token and token != self.kite.token:
                self.kite.token = token
                try:
                    self.kite.check_login()
                    return True
                except KiteError as e:
                    if e.status != 403:
                        self.kite.token = None                # network trouble: try again
            m = self.minute()
            if m >= deadline:
                return False
            if reminders and m >= reminders[0]:
                reminders = [x for x in reminders if x > m]
                self.tg.send("Please log in to Kite for today. No login by "
                             f"{deadline // 60:02d}:{deadline % 60:02d} means no trading.")
            self.clock.sleep(5)

    def _prepare(self):
        """Load this month's stocks and decide directions. Returns a problem, or None."""
        picks = settings.read_picks(self.cfg.data.data_dir / "live_shortlist.csv")[self.day[:7]]
        known = self.kite.instruments()
        self.tokens = {s: known[s] for s in picks if s in known}
        today = self.clock.now().date()
        history = {s: sessions(self.kite.candles_between(
            t, today - timedelta(days=30), today - timedelta(days=1))) for s, t in self.tokens.items()}
        market = sorted({d for days in history.values() for d in days})
        prior = market[-self.cfg.strategy.history_days:]
        if len(prior) < self.cfg.strategy.history_days or \
                prior[-1] < f"{today - timedelta(days=7)}":
            return "Kite returned too little recent price history"
        stocks = []
        for rank, s in enumerate(picks, 1):
            days = history.get(s, {})
            ctx = None
            direction = "no data"
            if all(d in days for d in prior):
                ctx = make_context([days[d] for d in prior], self.cfg.strategy)
                direction = {1: "LONG", -1: "SHORT"}[ctx.side] if ctx else "none"
            if ctx:
                stocks.append((s, ctx))
            self.rows.append({"rank": rank, "symbol": s, "direction": direction})
        self.engine = DayEngine(self.day, stocks, self.cfg)
        self._save_state()
        names = {k: [r["symbol"] for r in self.rows if r["direction"] == k]
                 for k in ("LONG", "SHORT", "none", "no data")}
        self.tg.send(f"Shortlist for {self.day}\n"
                     + "\n".join(f"{label}: {', '.join(names[k]) or '-'}" for k, label in (
                         ("LONG", "Long only"), ("SHORT", "Short only"), ("none", "No direction")))
                     + (f"\nNo data: {', '.join(names['no data'])}" if names["no data"] else ""))
        return None

    def _watch(self):
        """Follow prices until square-off. Returns False if the market never opened."""
        e, ses = self.engine, self.cfg.session
        e.on_open, e.on_close = self._opened, self._closed
        self.last_good = self.clock.now()
        while True:
            m = self.minute()
            if m >= ses.flat_time + 2:
                return True
            if (self.run_dir / f"{self.day}.stop").exists() and e.halted != "stopped by you":
                e.halted = "stopped by you"
                self.tg.send("EMERGENCY STOP: no more trades today.")
                if e.pos:
                    e.record((e.pos.close_at_last()[0], "emergency stop"), m)
                self._save_state()
            if m < OPEN:
                self.last_good = self.clock.now()
                self.clock.sleep(1)
                continue
            if not e.pos and not e.pending and (self.done >= ses.entry_end - 1 or (
                    e.halted == "stopped by you")):
                self.clock.sleep(20)                          # nothing left to follow
                continue
            try:
                self._poll(m)
                self.failing = False
            except KiteError as err:
                self._poll_failed(err)
            if not self.last_trade and not self.failing and m >= CLOSED_CHECK:
                return False
            quiet = (self.clock.now() - self.last_good).total_seconds()
            if quiet > self.cfg.daily.data_loss_seconds and not e.halted \
                    and (self.last_trade or self.failing):
                e.halted = "price data lost"
                self.tg.send(f"PRICE DATA LOST for {quiet:.0f} seconds. No new trades today."
                             + (f" {e.pos.symbol} is still open and is managed again as soon as "
                                "prices return." if e.pos else ""))
                self._save_state()
            self.clock.sleep(self.cfg.daily.poll_seconds)

    # -- prices to candles ---------------------------------------------------- #
    def _needed(self):
        """Stocks still being followed."""
        if self.done >= self.cfg.session.entry_end - 1:
            return [self.engine.pos.symbol] if self.engine.pos else []
        return list(self.tokens)

    def _poll(self, m):
        quotes = self.kite.quotes(self._needed())
        newest = self.last_trade
        for sym, q in quotes.items():
            newest = max(newest, self._add_quote(sym, q))
        e = self.engine
        if newest:
            if (not self.last_trade and m > OPEN) or self.done < m - 2:
                self.partial = m                              # late start, restart or data gap
            if self.done < m - 1 and (self.done < m - 2 or self.partial > self.done):
                self._catch_up(m - 1)
            elif self.done == m - 2:
                self._close_minute(m - 1, {s: Candle(m - 1, *b.pop(m - 1))
                                           for s, b in self.bars.items() if m - 1 in b})
            if e.pending and e.pending[3] == m - 1 and m in self.bars.get(e.pending[0], {}):
                e.fill(m, quotes[e.pending[0]]["last_price"])
                self._save_state()
        if newest > self.last_trade:
            self.last_trade, self.last_good = newest, self.clock.now()

    def _add_quote(self, sym, q):
        """Add one price snapshot to its minute. Returns the trade time, or '' if not today's."""
        when = q.get("last_trade_time") or ""
        if when[:10] != self.day or when[11:16] < "09:15":
            return ""
        m, p, day = settings.minutes(when[11:16]), q["last_price"], q["ohlc"]
        if m <= self.done:
            return when
        first = day["open"] if m == OPEN and sym not in self.seen else p
        volume, high, low = self.seen.get(sym, (0, float("-inf"), float("inf")))
        self.seen[sym] = (q["volume"], day["high"], day["low"])
        b = self.bars.setdefault(sym, {}).setdefault(m, [first, first, first, first, 0])
        b[1], b[2], b[3] = max(b[1], p), min(b[2], p), p
        if day["high"] > high:                                # a new high between two snapshots
            b[1] = max(b[1], day["high"])
        if day["low"] < low:
            b[2] = min(b[2], day["low"])
        b[4] += max(0, q["volume"] - volume)
        return when

    def _close_minute(self, m, candles):
        self.engine.close_minute(m, candles)
        self.done = m
        self._save_state()

    def _catch_up(self, last):
        """Rebuild missed minutes from Kite's candles. Old signals are never traded."""
        e = self.engine
        today = self.clock.now().date()
        missed = {}
        for s in self._needed():
            raw = self.kite.candles_between(self.tokens[s], today, today, tries=2)
            for c in sessions(raw, complete=False).get(self.day, []):
                if self.done < c.m <= last:
                    missed.setdefault(c.m, {})[s] = c
        if last not in missed and self.clock.now().second < 30:
            return                                            # Kite has not published it yet
        halted, e.halted = e.halted, e.halted or "missed while offline"
        for m in range(self.done + 1, last + 1):
            e.close_minute(m, missed.get(m, {}))
        e.halted = halted
        self.done = last
        for b in self.bars.values():
            for m in [m for m in b if m <= last]:
                del b[m]
        self._save_state()

    def _poll_failed(self, err):
        self.failing = True
        print(f"Price request failed: {err}", flush=True)
        if err.status == 403:
            token = login.read(self.cfg, self.day)
            if token and token != self.kite.token:
                self.kite.token = token
            elif not self.login_told:
                self.login_told = True
                self.tg.send("KITE LOGIN ENDED EARLY. Please log in again.")

    # -- alerts and records ---------------------------------------------------- #
    def _opened(self, pos):
        self._save_state()
        c, side = self.cfg.costs, pos.side
        entry, stop = pos.entry * side, pos.stop * side
        at_risk = -net_pnl(side, pos.qty, entry, stop * (1 - side * c.slippage_pct / 100), c)[0]
        self.tg.send(f"TRADE OPENED: {'LONG' if side > 0 else 'SHORT'} {pos.symbol}\n"
                     f"Quantity {pos.qty} @ {entry:,.2f}\n"
                     f"Stop {stop:,.2f} | Target {pos.target * side:,.2f}\n"
                     f"At risk {rs(at_risk)} including costs")

    def _closed(self, t):
        ledger.put_day(self.cfg, "trades.csv", self.mode, self.day, self.engine.trades)
        result = "PROFIT BOOKED" if t["pnl"] > 0 else "LOSS BOOKED"
        if t["reason"] == "end of day":
            result = "SQUARED OFF, " + result
        self.tg.send(f"{result}: {t['side']} {t['symbol']}\n"
                     f"{t['qty']} @ {t['entry']:,.2f} -> {t['exit']:,.2f} ({t['reason']})\n"
                     f"Net {rs(t['pnl'])} ({t['r']:+.2f}R) after {rs(t['charges'])} charges\n"
                     f"Today {rs(sum(x['pnl'] for x in self.engine.trades))}")
        if self.engine.limit_reached() and not self.limit_told:
            self.limit_told = True
            self.tg.send("Daily limit reached. No more trades today.")

    def _finish(self):
        e = self.engine
        e.on_close = self._closed
        if e.pos:                                             # prices never came back
            self.tg.send(f"WARNING: no recent price for {e.pos.symbol}. "
                         "Closing the paper trade at its last known price.")
            e.record(e.pos.close_at_last(), self.minute())
        self.tg.send("SQUARED OFF: no open positions.")
        for r in self.rows:
            r["result"] = e.outcome.get(r["symbol"]) or (
                "no setup" if r["direction"] in ("LONG", "SHORT") else "not watched")
        self._report("traded" if not e.halted else f"halted: {e.halted}", e.trades)

    def _no_trading(self, why):
        self.tg.send(f"NOT TRADING TODAY: {why}.")
        self._report(f"not traded: {why}", [])

    def _report(self, status, trades):
        """Write the ledger, back it up and share it."""
        cfg = self.cfg
        wins, net = sum(t["pnl"] > 0 for t in trades), sum(t["pnl"] for t in trades)
        ledger.put_day(cfg, "trades.csv", self.mode, self.day, trades)
        ledger.put_day(cfg, "shortlist.csv", self.mode, self.day, self.rows)
        row = {"status": status, "watched": len(self.rows),
               "with_direction": sum(r["direction"] in ("LONG", "SHORT") for r in self.rows),
               "signals": self.engine.stats["signals"] if self.engine else 0,
               "trades": len(trades), "wins": wins, "losses": len(trades) - wins,
               "charges": round(sum(t["charges"] for t in trades), 2), "net": round(net, 2),
               "balance": round(ledger.balance(cfg, self.mode), 2)}
        ledger.put_day(cfg, "daily.csv", self.mode, self.day, [row])
        self.tg.send(f"DAY SUMMARY {self.day}\nStatus: {status}\n"
                     f"Signals {row['signals']} | Trades {len(trades)} "
                     f"({wins} won, {row['losses']} lost)\n"
                     f"Charges {rs(row['charges'])}\nNet {rs(net)}\nBalance {rs(row['balance'])}")
        for path in ledger.day_files(cfg, self.mode, self.day):
            self.tg.send_file(path)
        try:
            book = ledger.workbook(cfg)
            ledger.backup(cfg, [book] if book else [])
        except Exception as e:
            print(f"Ledger backup failed: {e}", flush=True)
            self.tg.send("WARNING: the Excel ledger or its backup failed. The CSV files are safe.")
        self._mark_done()

    # -- crash recovery -------------------------------------------------------- #
    def _save_state(self):
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_bytes(pickle.dumps((self.done, self.tokens, self.rows, self.engine)))
        settings.replace(tmp, self.state_file)

    def _load_state(self):
        if self.state_file.exists():
            self.done, self.tokens, self.rows, self.engine = pickle.loads(self.state_file.read_bytes())

    def _mark_done(self):
        self.done_file.touch()
        self.state_file.unlink(missing_ok=True)
        if not self.tg.flush(600):
            print("Some Telegram messages could not be sent.", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--stop", action="store_true", help="emergency stop for today")
    ap.add_argument("--live", action="store_true", help="not available yet")
    args = ap.parse_args()
    if args.live or os.environ.get("TRADING_MODE", "paper") != "paper":
        raise SystemExit("Live trading is not built yet. It stays locked until the final backtest "
                         "passes and paper trading is finished.")
    cfg = settings.load()
    if args.stop:
        path = cfg.data.data_dir / "run" / f"{Clock().now():%Y-%m-%d}.stop"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        print("Emergency stop requested. Watch Telegram for confirmation.")
        return
    tg = telegram.connect("paper")
    try:
        key = cloud.secret("kite-api-key", "KITE_API_KEY")
        if not key:
            raise SystemExit("Set KITE_API_KEY first.")
        Trader(cfg, Kite(key), tg).run()
    except (Exception, KiteError) as e:
        traceback.print_exc()
        tg.send(f"PROGRAM ERROR ({type(e).__name__}). On the VM it restarts by itself; "
                "check the log if this repeats.")
        tg.flush(30)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
