#!/usr/bin/env python3
"""
orderflow_bot.py - real-time order-flow strategy for MNQ (Micro Nasdaq-100 futures)

Rules follow the four steps Chris Creamer describes in the IQCapital video:
  1 ENVIRONMENT   is value building higher or lower? positive or negative gamma?
  2 LOCATION      70.5-88.6% pullback of the day's leg, outside the value area
  3 CONFIRMATION  sellers absorbed at the low, then a second push fails higher up
  4 EXECUTION     stop beyond the failed sellers, target the swing, trail behind buyers
Shorts are the exact mirror image.

USAGE
  python orderflow_bot.py demo                         simulated data, no account needed
  python orderflow_bot.py replay --csv ticks.csv       your own historical ticks
  python orderflow_bot.py live                         live IBKR data, simulated fills
  python orderflow_bot.py live --execute               sends orders to an IBKR PAPER account
  python orderflow_bot.py live --execute --real-money  sends orders to a REAL account

  Gamma levels, read off your GEX platform before the open (in MNQ prices):
      --gamma-flip 20150 --call-wall 20300 --put-wall 19900
  Skip entries around scheduled news (New York time):  --news 10:00

REPLAY CSV COLUMNS
  ts (ISO time or epoch seconds; no timezone = UTC), price, size,
  and optionally side (1 = aggressive buyer, -1 = aggressive seller) or bid, ask.
  Needs at least two full prior sessions before the first tradable day.

LIVE REQUIREMENTS
  pip install ib_async ; TWS or IB Gateway running with API access enabled ;
  a CME real-time market data subscription.

Educational code, not financial advice. Futures can lose more than you deposit.
"""
from __future__ import annotations

import argparse
import csv
import math
import os
import time as clock
from collections import defaultdict, deque
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")


# --------------------------------------------------------------------------- #
# Settings.  [video] = stated in the video.  [mine] = a number I had to choose. #
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Config:
    symbol: str = "MNQ"
    tick: float = 0.25
    point_value: float = 2.0            # USD per point per MNQ contract
    bar_sec: int = 300                  # [video] 5-minute candles

    # Session (New York time; keep these on 5-minute boundaries)
    entry_start: time = time(9, 30)     # [video] New York open
    entry_end: time = time(11, 0)       # [video] first 90 minutes only
    flat_time: time = time(15, 55)      # [mine] never hold past the cash close
    news: tuple = ()                    # times to avoid
    news_pad_min: int = 5               # [mine]

    # Location
    fib_top: float = 0.705              # [video]
    fib_bottom: float = 0.886           # [video] a trade beyond this kills the setup
    value_area: float = 0.70            # [mine] standard value-area definition
    profile_row: float = 1.0            # [mine] volume-profile row, in points
    min_leg_pts: float = 60.0           # [mine] ignore tiny legs
    zone_fully_outside_value: bool = True  # False = use only the part outside value

    # Confirmation
    min_bar_volume: float = 20_000      # [video] contracts per 5-minute candle
    extreme_frac: float = 1 / 3         # [mine] how much of the candle is "the extreme"
    extreme_vol_share: float = 0.40     # [mine] share of volume traded there
    extreme_delta: float = -0.10        # [mine] delta / volume there (sellers aggressive)
    retest_bars: int = 2                # [mine] candles allowed for the second attempt
    min_pullback_pts: float = 3.0       # [mine]
    imbalance_ratio: float = 4.0        # [video] 400%
    imbalance_min_vol: float = 20       # [mine] ignore imbalances on tiny volume
    min_imbalances: int = 2             # [mine]

    # Execution and risk
    stop_buffer_pts: float = 1.0        # [mine]
    target_buffer_pts: float = 1.0      # [mine] exit just in front of the swing
    min_rr: float = 1.5                 # [video] typical result is 1.5-2R
    risk_usd: float = 100.0             # [mine] max loss per trade before slippage
    max_contracts: int = 5              # [mine]
    max_trades_day: int = 2             # [video] normally 0-2 trades
    max_consec_losses: int = 2          # [video]
    max_daily_loss_usd: float = 250.0   # [mine]
    commission_side: float = 0.75       # [mine] USD per contract per side, check yours
    slippage_ticks: int = 1             # [mine] simulated fills only
    entry_limit_ticks: int = 8          # [mine] worst entry accepted on real orders


# --------------------------------------------------------------------------- #
# Market data structures                                                      #
# --------------------------------------------------------------------------- #
class TickClassifier:
    """Was the aggressor a buyer (+1) or a seller (-1)?"""

    def __init__(self):
        self.bid = self.ask = self.last = None
        self.prev_side = 0

    def quote(self, bid, ask):
        if bid and ask and bid > 0 and ask >= bid:
            self.bid, self.ask = bid, ask

    def side(self, price):
        if self.ask is not None and price >= self.ask:
            s = 1
        elif self.bid is not None and price <= self.bid:
            s = -1
        elif self.last is None or price == self.last:
            s = self.prev_side
        else:
            s = 1 if price > self.last else -1
        self.last, self.prev_side = price, s
        return s


class Bar:
    """Candle plus footprint: aggressive sell and buy volume at every price."""
    __slots__ = ("start", "tick", "o", "h", "l", "c", "vol", "delta", "fp", "partial")

    def __init__(self, start, tick, partial=False):
        self.start, self.tick, self.partial = start, tick, partial
        self.o = self.h = self.l = self.c = None
        self.vol = self.delta = 0.0
        self.fp = {}                                  # price index -> [sell, buy]

    def add(self, price, size, side):
        if self.o is None:
            self.o = self.h = self.l = price
        elif price > self.h:
            self.h = price
        elif price < self.l:
            self.l = price
        self.c = price
        self.vol += size
        self.delta += side * size
        cell = self.fp.setdefault(round(price / self.tick), [0.0, 0.0])
        if side > 0:
            cell[1] += size
        elif side < 0:
            cell[0] += size
        else:                                         # unknown aggressor: split it
            cell[0] += size / 2
            cell[1] += size / 2

    def mirror(self):
        m = Bar(self.start, self.tick, self.partial)
        m.o, m.h, m.l, m.c = -self.o, -self.l, -self.h, -self.c
        m.vol, m.delta = self.vol, -self.delta
        m.fp = {-k: [b, s] for k, (s, b) in self.fp.items()}
        return m

    def poc(self):
        return max(self.fp, key=lambda k: sum(self.fp[k])) * self.tick

    def low_extreme(self, frac):
        """(volume, delta) traded in the lowest `frac` of the candle."""
        top = self.l + frac * (self.h - self.l)
        sell = buy = 0.0
        for k, (s, b) in self.fp.items():
            if k * self.tick <= top:
                sell += s
                buy += b
        return sell + buy, buy - sell

    def buy_imbalances(self, ratio, min_vol):
        """Diagonal imbalances: buyers at a price vs sellers one tick below."""
        return sum(1 for k, (_, b) in self.fp.items()
                   if b >= min_vol and b >= ratio * max(self.fp.get(k - 1, (0, 0))[0], 1))


@dataclass(frozen=True)
class Value:
    val: float
    poc: float
    vah: float

    def mirror(self):
        return Value(-self.vah, -self.poc, -self.val)


def value_area(profile, row, pct):
    """Expand from the point of control until `pct` of volume is covered."""
    if not profile:
        return None
    poc = max(profile, key=profile.get)
    lo = hi = poc
    kmin, kmax = min(profile), max(profile)
    need, got = pct * sum(profile.values()), profile[poc]
    while got < need and (lo > kmin or hi < kmax):
        up = profile.get(hi + 1, 0.0) if hi < kmax else -1.0
        dn = profile.get(lo - 1, 0.0) if lo > kmin else -1.0
        if up >= dn:
            hi += 1
            got += up
        else:
            lo -= 1
            got += dn
    return Value(lo * row, poc * row, hi * row)


# --------------------------------------------------------------------------- #
# Setup logic, written once for longs. Shorts feed it mirrored (negated) data. #
# --------------------------------------------------------------------------- #
class Setup:
    def __init__(self, d, cfg):
        self.d, self.cfg = d, cfg
        self.new_day()

    def new_day(self):
        self.run_min, self.hi, self.lo = math.inf, -math.inf, None
        self.top = self.bottom = None
        self.hi_ts = self.touch_ts = None
        self.dead = False
        self.note = "no leg yet"
        self.reset()

    def reset(self):
        self.absorb = None
        self.retest = None
        self.retest_count = 0

    # -- location ----------------------------------------------------------- #
    def track(self, p, ts):
        if p < self.run_min:
            self.run_min = p
        if p > self.hi:                               # new swing extreme = new leg
            self.hi, self.lo, self.hi_ts = p, self.run_min, ts
            rng = self.hi - self.lo
            self.top = self.hi - self.cfg.fib_top * rng
            self.bottom = self.hi - self.cfg.fib_bottom * rng
            self.touch_ts, self.dead = None, False
            self.note = "waiting for pullback into zone"
            self.reset()
            return
        if self.touch_ts is None and p <= self.top:
            self.touch_ts = ts
        if not self.dead and p < self.bottom:
            self.dead = True
            self.note = "invalid: traded beyond 88.6%"
            self.reset()

    def zone(self, value):
        """(top, bottom) in mirrored coordinates, or None with the reason noted."""
        c = self.cfg
        if self.dead or self.lo is None:
            return None
        if self.hi - self.lo < c.min_leg_pts:
            self.note = "leg too small"
            return None
        top = self.top
        if top >= value.val:
            if c.zone_fully_outside_value or self.bottom >= value.val:
                self.note = "zone overlaps the value area"
                return None
            top = value.val - c.tick
        return top, self.bottom

    def has_internal_swing(self, bars):
        """A swing low between the leg high and the first touch of the zone."""
        b = [x for x in bars if x.start + self.cfg.bar_sec > self.hi_ts and x.start <= self.touch_ts]
        lows = [(-x.h if self.d < 0 else x.l) for x in b]
        return any(lows[i - 1] > lows[i] < lows[i + 1] for i in range(1, len(lows) - 1))

    # -- confirmation part 1: absorption, judged on the closed candle -------- #
    def on_bar_close(self, m, bars, value):
        c = self.cfg
        if self.absorb is not None:                   # already waiting for the retest
            self.retest_count += 1
            self.retest = None
            if self.retest_count >= c.retest_bars:
                self.reset()
                self.note = "no second failure in time"
            return
        z = self.zone(value)
        if z is None:
            return
        top, bottom = z
        if not bottom <= m.l <= top:
            self.note = "waiting for pullback into zone"
            return
        if m.partial:
            self.note = "candle incomplete (data gap)"
            return
        if m.vol < c.min_bar_volume:
            self.note = f"participation too low ({m.vol:,.0f})"
            return
        if not self.has_internal_swing(bars):
            self.note = "no internal swing before the zone"
            return
        vol, delta = m.low_extreme(c.extreme_frac)
        absorbed = (vol >= c.extreme_vol_share * m.vol
                    and delta <= c.extreme_delta * vol
                    and m.poc() <= (m.h + m.l) / 2)
        if not absorbed:
            self.note = "in zone, no absorption"
        elif m.c <= m.o:
            self.note = "absorption, but candle did not flip"
        else:
            self.absorb = m
            self.note = "absorption seen, waiting for second failure"

    # -- confirmation part 2: second failure and flip, judged tick by tick --- #
    def on_tick(self, p, size, side, bar_start):
        a = self.absorb
        if a is None:
            return None
        c = self.cfg
        if p <= a.l:                                  # sellers got through after all
            self.reset()
            self.note = "sellers broke the absorption low"
            return None
        r = self.retest
        if r is None:
            r = self.retest = {"o": p, "l": p, "delta": 0.0, "sold": 0.0,
                               "since": Bar(bar_start, c.tick)}
        r["delta"] += side * size
        if p < r["l"]:
            r["l"], r["sold"] = p, r["delta"]
            r["since"] = Bar(bar_start, c.tick)       # restart the count from this low
            return None
        r["since"].add(p, size, side)
        if (p > r["o"]
                and r["o"] - r["l"] >= c.min_pullback_pts
                and r["sold"] < 0
                and r["since"].delta > 0
                and r["since"].buy_imbalances(c.imbalance_ratio, c.imbalance_min_vol)
                >= c.min_imbalances):
            sig = (p, a.l - c.stop_buffer_pts, self.hi - c.target_buffer_pts)
            self.reset()
            self.note = "signal fired"
            return sig
        return None


# --------------------------------------------------------------------------- #
# Brokers                                                                     #
# --------------------------------------------------------------------------- #
@dataclass
class Position:
    d: int
    qty: int
    entry: float
    stop: float
    target: float
    risk: float                     # initial risk in points
    ts: float
    reclaimed: bool = False         # price has closed back inside value
    stop_note: str = "stop"


def close_out(cfg, pos, price, ts, reason):
    pnl = ((price - pos.entry) * pos.d * cfg.point_value - 2 * cfg.commission_side) * pos.qty
    return {"opened": iso(pos.ts), "closed": iso(ts), "side": "LONG" if pos.d > 0 else "SHORT",
            "qty": pos.qty, "entry": pos.entry, "exit": price, "pnl_usd": round(pnl, 2),
            "r": round(pnl / (pos.risk * cfg.point_value * pos.qty), 2), "reason": reason}


class PaperBroker:
    """Simulated fills: slippage on entries and stops, targets need a trade-through."""

    def __init__(self, cfg):
        self.cfg, self.pos = cfg, None

    def enter(self, d, qty, price, stop, target, ts):
        fill = price + d * self.cfg.slippage_ticks * self.cfg.tick
        self.pos = Position(d, qty, fill, stop, target, abs(fill - stop), ts)
        return self.pos

    def move_stop(self, stop, note):
        self.pos.stop, self.pos.stop_note = stop, note

    def close(self, price, ts, reason):
        fill = price - self.pos.d * self.cfg.slippage_ticks * self.cfg.tick
        trade = close_out(self.cfg, self.pos, fill, ts, reason)
        self.pos = None
        return trade

    def poll(self, price, ts):
        p = self.pos
        if p is None:
            return None
        if (price - p.stop) * p.d <= 0:
            return self.close(price, ts, p.stop_note)
        if (price - p.target) * p.d > 0:
            self.pos = None
            return close_out(self.cfg, p, p.target, ts, "target")
        return None


class IBKRBroker:
    """Bracket orders, so the stop and target always rest at the broker."""
    DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}

    def __init__(self, cfg, ib, contract):
        self.cfg, self.ib, self.contract, self.pos = cfg, ib, contract, None
        self.parent = self.tp = self.sl = None

    def _wait(self, test, seconds):
        end = clock.monotonic() + seconds
        while not test() and clock.monotonic() < end:
            self.ib.sleep(0.05)
        return test()

    def _done(self, trade):
        return trade.orderStatus.status in self.DONE

    def _net(self):
        return int(self.parent.filled() - self.tp.filled() - self.sl.filled())

    def _cancel_all(self):
        for t in (self.parent, self.tp, self.sl):
            if not self._done(t):
                self.ib.cancelOrder(t.order)
        if not self._wait(lambda: all(map(self._done, (self.parent, self.tp, self.sl))), 5):
            raise RuntimeError("Orders did not cancel. CHECK YOUR POSITION IN TWS NOW.")

    def _market_out(self, d, qty):
        from ib_async import MarketOrder
        t = self.ib.placeOrder(self.contract, MarketOrder("SELL" if d > 0 else "BUY", qty))
        if not self._wait(lambda: t.orderStatus.status == "Filled", 10):
            raise RuntimeError("Exit order not filled. CHECK YOUR POSITION IN TWS NOW.")
        return t.orderStatus.avgFillPrice

    def enter(self, d, qty, price, stop, target, ts):
        limit = price + d * self.cfg.entry_limit_ticks * self.cfg.tick
        orders = self.ib.bracketOrder("BUY" if d > 0 else "SELL", qty, limit, target, stop)
        for o in orders:
            o.tif, o.outsideRth = "DAY", True
        self.parent, self.tp, self.sl = [self.ib.placeOrder(self.contract, o) for o in orders]
        if not self._wait(lambda: self.parent.orderStatus.status == "Filled", 5):
            self._cancel_all()                        # unfilled or partial: back out
            if self._net():
                self._market_out(d, self._net())
            log("ENTRY NOT FULLY FILLED - cancelled, position flat")
            return None
        fill = self.parent.orderStatus.avgFillPrice
        self.pos = Position(d, qty, fill, stop, target, abs(fill - stop), ts)
        return self.pos

    def move_stop(self, stop, note):
        self.sl.order.auxPrice = stop
        self.ib.placeOrder(self.contract, self.sl.order)
        self.pos.stop, self.pos.stop_note = stop, note

    def close(self, price, ts, reason):
        self._cancel_all()
        pos, net = self.pos, self._net()
        if net == 0:                                  # stop or target filled first
            return self.poll(price, ts)
        fill = self._market_out(pos.d, net)
        self.pos = None
        return close_out(self.cfg, pos, fill, ts, reason)

    def poll(self, price, ts):
        if self.pos is None:
            return None
        for t, reason in ((self.sl, self.pos.stop_note), (self.tp, "target")):
            if t.orderStatus.status == "Filled":
                pos, self.pos = self.pos, None
                return close_out(self.cfg, pos, t.orderStatus.avgFillPrice, ts, reason)
        if self._done(self.sl):                       # stop vanished: never run naked
            return self.close(price, ts, "stop order lost")
        return None


# --------------------------------------------------------------------------- #
# Engine                                                                      #
# --------------------------------------------------------------------------- #
def iso(ts):
    return datetime.fromtimestamp(ts, NY).isoformat(timespec="seconds")


def log(msg):
    print(msg, flush=True)


class Engine:
    def __init__(self, cfg, broker, gamma_flip=None, call_wall=None, put_wall=None,
                 journal=None, verbose=True):
        self.cfg, self.broker, self.journal, self.verbose = cfg, broker, journal, verbose
        self.gamma_flip, self.call_wall, self.put_wall = gamma_flip, call_wall, put_wall
        self.setups = {1: Setup(1, cfg), -1: Setup(-1, cfg)}
        self.trades = []
        self.bucket = self.bar = self.day = self.segment = None
        self.bars = []                                # this trading day's 5-minute candles
        self.hours = []                               # [start, high, low]
        self.profile = defaultdict(float)
        self.rth_values = deque(maxlen=2)             # last two cash-session value areas
        self.value = None                             # overnight value area, frozen at open
        self.bias = 0
        self.can_enter = self.must_flat = False
        self.gap = False
        self.halted = False                           # set to stop new entries
        self._reset_risk()

    def _reset_risk(self):
        self.n_trades = self.losses_in_row = 0
        self.day_pnl = 0.0

    def restore(self, rows):
        """Re-apply today's limits after a restart."""
        for r in rows:
            self._count(float(r["pnl_usd"]), float(r["r"]))

    def _count(self, pnl, r):
        self.n_trades += 1
        self.day_pnl += pnl
        if r <= -0.25:
            self.losses_in_row += 1
        elif r >= 0.25:                               # scratches do not break a streak
            self.losses_in_row = 0

    def mark_gap(self):
        """Data was interrupted: do not judge the current candle."""
        self.gap = True
        if self.bar:
            self.bar.partial = True
        for s in self.setups.values():
            s.reset()

    # -- main entry point ---------------------------------------------------- #
    def on_tick(self, ts, price, size, side, warmup=False):
        b = int(ts // self.cfg.bar_sec)
        if self.bucket is None or b > self.bucket:
            self._roll(b, warmup)
        self.bar.add(price, size, side)
        if self.segment != "post":
            self.profile[math.floor(price / self.cfg.profile_row)] += size
        hour = self.hours[-1]
        if price > hour[1]:
            hour[1] = price
        if price < hour[2]:
            hour[2] = price
        for d, s in self.setups.items():
            s.track(d * price, ts)
        if warmup:
            return

        closed = self.broker.poll(price, ts)
        if closed:
            self._record(closed)
        pos = self.broker.pos
        if pos is not None:
            if self.must_flat:
                self._record(self.broker.close(price, ts, "end of day"))
            else:
                self._milestones(pos, price)
        elif self.bias and self.can_enter:
            s = self.setups[self.bias]
            sig = s.on_tick(self.bias * price, size, side * self.bias, self.bar.start)
            if sig:
                self._enter(ts, *sig)

    # -- candle and session changes ------------------------------------------ #
    def _roll(self, b, warmup):
        c = self.cfg
        if self.bar is not None:
            self._bar_closed(self.bar, warmup)
        self.bucket = b
        start = b * c.bar_sec
        t = datetime.fromtimestamp(start, NY)
        tm = t.time()
        day = (t + timedelta(hours=6)).date()         # futures day starts 18:00 NY
        seg = ("rth" if time(9, 30) <= tm < time(16) else
               "post" if time(16) <= tm < time(18) else "overnight")
        if self.day is not None and (day, seg) != (self.day, self.segment):
            va = value_area(self.profile, c.profile_row, c.value_area)
            if self.segment == "rth" and va:
                self.rth_values.append(va)
            if self.segment == "overnight" and seg == "rth" and day == self.day and va:
                self._cash_open(va, start, warmup)
            self.profile.clear()
        if day != self.day:
            self.bars.clear()
            self.value, self.bias = None, 0
            self._reset_risk()
            for s in self.setups.values():
                s.new_day()
        self.day, self.segment = day, seg
        if not self.hours or start - self.hours[-1][0] >= 3600:
            self.hours.append([start - start % 3600, -math.inf, math.inf])
            del self.hours[:-120]
        minute = tm.hour * 60 + tm.minute
        near_news = any(n.hour * 60 + n.minute - c.news_pad_min < minute + c.bar_sec / 60
                        and minute < n.hour * 60 + n.minute + c.news_pad_min for n in c.news)
        self.can_enter = c.entry_start <= tm < c.entry_end and not near_news
        self.must_flat = tm >= c.flat_time or seg != "rth"
        self.bar = Bar(start, c.tick, partial=self.gap)
        self.gap = False

    def _hourly_structure(self):
        """+1 higher highs and lows, -1 lower highs and lows, 0 mixed."""
        h = self.hours[:-1]
        hi = [h[i][1] for i in range(1, len(h) - 1) if h[i - 1][1] < h[i][1] >= h[i + 1][1]]
        lo = [h[i][2] for i in range(1, len(h) - 1) if h[i - 1][2] > h[i][2] <= h[i + 1][2]]
        if len(hi) < 2 or len(lo) < 2:
            return 0
        if hi[-1] > hi[-2] and lo[-1] > lo[-2]:
            return 1
        if hi[-1] < hi[-2] and lo[-1] < lo[-2]:
            return -1
        return 0

    def _cash_open(self, va, ts, warmup):
        """Step 1: freeze the overnight value area and decide the bias."""
        self.value = va
        if len(self.rth_values) == 2:
            a, b = self.rth_values
            if b.val > a.val and b.vah > a.vah and va.poc > b.poc:
                self.bias = 1
            elif b.val < a.val and b.vah < a.vah and va.poc < b.poc:
                self.bias = -1
        if self._hourly_structure() == -self.bias:    # hourly chart disagrees
            self.bias = 0
        if self.verbose and not warmup:
            self.describe(ts)

    def describe(self, ts):
        if self.value is None:
            log("No overnight value area for today yet.")
            return
        v = self.value
        log(f"\n=== {iso(ts)[:16]} CASH SESSION | bias "
            f"{ {1: 'LONG', -1: 'SHORT', 0: 'NONE - stand aside'}[self.bias]} | "
            f"overnight value {v.val:.0f}-{v.vah:.0f}, POC {v.poc:.0f}")

    def _gamma(self, price):
        if self.gamma_flip is None:
            return "n/a"
        return "positive (choppy)" if price > self.gamma_flip else "negative (fast)"

    def _bar_closed(self, bar, warmup):
        prev = self.bars[-1] if self.bars else None
        self.bars.append(bar)
        if warmup or self.segment != "rth" or self.value is None or not self.bias:
            return
        d, pos = self.bias, self.broker.pos
        if pos is not None:
            if prev and pos.ts < bar.start:
                self._manage(pos, bar, prev)
            return
        if not self.can_enter:
            return
        s = self.setups[d]
        m = bar if d > 0 else bar.mirror()
        s.on_bar_close(m, self.bars, self.value if d > 0 else self.value.mirror())
        if self.verbose:
            edges = sorted((d * s.top, d * s.bottom))
            log(f"{iso(bar.start)[11:16]} C {bar.c:.2f} vol {bar.vol:>7,.0f} delta {bar.delta:>+7,.0f}"
                f" | gamma {self._gamma(bar.c)} | zone {edges[0]:.0f}-{edges[1]:.0f} | {s.note}")

    # -- execution ----------------------------------------------------------- #
    def _enter(self, ts, p, stop, target):
        c, d = self.cfg, self.bias
        risk, reward = p - stop, target - p
        qty = min(c.max_contracts, int(c.risk_usd / (risk * c.point_value)))
        block = None
        if self.halted:
            block = "trading halted"
        elif self.n_trades >= c.max_trades_day:
            block = "daily trade limit"
        elif self.losses_in_row >= c.max_consec_losses:
            block = "consecutive loss limit"
        elif self.day_pnl <= -c.max_daily_loss_usd:
            block = "daily loss limit"
        elif reward < c.min_rr * risk:
            block = f"reward/risk only {reward / risk:.1f}"
        elif qty < 1:
            block = f"stop needs ${risk * c.point_value:.0f} risk per contract"
        side = "LONG" if d > 0 else "SHORT"
        if block:
            log(f"{iso(ts)[11:19]} {side} signal skipped: {block}")
            return
        rnd = lambda x: round(d * x / c.tick) * c.tick
        pos = self.broker.enter(d, qty, rnd(p), rnd(stop), rnd(target), ts)
        if pos:
            log(f"{iso(ts)[11:19]} >>> {side} {qty} {c.symbol} @ {pos.entry:.2f}  stop {pos.stop:.2f}"
                f"  target {pos.target:.2f}  ({reward / risk:.1f}R)")

    def _raise_stop(self, pos, level, note):
        """Tighten only, never loosen."""
        level = round(level / self.cfg.tick) * self.cfg.tick
        if (level - pos.stop) * pos.d > 0:
            self.broker.move_stop(level, note)
            log(f"         stop -> {level:.2f} ({note})")

    def _milestones(self, pos, price):
        """At the POC or the gamma wall, stop risking the original amount."""
        wall = self.call_wall if pos.d > 0 else self.put_wall
        for lvl in (self.value.poc, wall):
            if (lvl is not None and (lvl - pos.entry) * pos.d > 0 and (price - lvl) * pos.d > 0
                    and (pos.entry - pos.stop) * pos.d > 0):
                self._raise_stop(pos, pos.entry, "breakeven")

    def _manage(self, pos, bar, prev):
        """Effort versus result on each closed candle."""
        d, c = pos.d, self.cfg
        edge = self.value.val if d > 0 else self.value.vah
        inside = (bar.c - edge) * d > 0
        effort = bar.delta * d > 0
        progress = (bar.c - prev.c) * d > 0
        pos.reclaimed |= inside
        tested = ((bar.h if d > 0 else bar.l) - edge) * d >= 0
        if effort and not pos.reclaimed and (tested or not progress):
            if (bar.c - pos.entry) * d > 0:
                self._raise_stop(pos, pos.entry, "breakeven")
            else:
                self._record(self.broker.close(bar.c, bar.start + c.bar_sec, "failed to reclaim value"))
        elif effort and progress and pos.reclaimed:
            self._raise_stop(pos, (bar.l if d > 0 else bar.h) - d * c.stop_buffer_pts, "trail")

    def _record(self, trade):
        if not trade:
            return
        self.trades.append(trade)
        self._count(trade["pnl_usd"], trade["r"])
        log(f"{trade['closed'][11:19]} <<< EXIT @ {trade['exit']:.2f}  {trade['reason']}  "
            f"{trade['r']:+.2f}R  ${trade['pnl_usd']:+.2f}")
        if self.journal:
            new = not os.path.exists(self.journal)
            with open(self.journal, "a", newline="") as f:
                w = csv.DictWriter(f, trade.keys())
                if new:
                    w.writeheader()
                w.writerow(trade)


def summary(trades):
    if not trades:
        log("\nNo trades.")
        return
    wins = [t["pnl_usd"] for t in trades if t["pnl_usd"] > 0]
    loss = -sum(t["pnl_usd"] for t in trades if t["pnl_usd"] <= 0)
    log(f"\n{len(trades)} trades | win rate {len(wins) / len(trades):.0%} | "
        f"net ${sum(t['pnl_usd'] for t in trades):+,.2f} | "
        f"avg {sum(t['r'] for t in trades) / len(trades):+.2f}R | "
        f"profit factor {sum(wins) / loss if loss else float('inf'):.2f}")


# --------------------------------------------------------------------------- #
# Data sources                                                                #
# --------------------------------------------------------------------------- #
def demo_ticks(short=False, case="win"):
    """Three simulated days containing one textbook setup. Proves logic, not profit."""
    out = []

    def seg(t, secs, p0, p1, vol, buy=0.5, n=400):
        for i in range(n):
            p = round((p0 + (p1 - p0) * i / (n - 1)) * 4) / 4
            side = 1 if (i * 0.6180339887) % 1 < buy else -1
            out.append((t + secs * i / n, 40_000 - p if short else p, vol / n, -side if short else side))

    def at(day, h, m):
        return datetime(2026, 3, day, h, m, tzinfo=NY).timestamp()

    def balance(t0, t1, lo, hi, vol):
        t, up = t0, True
        while t < t1:
            seg(t, 300, lo if up else hi, hi if up else lo, vol, n=130)
            t, up = t + 300, not up

    balance(at(16, 9, 30), at(16, 16, 0), 19_900, 19_960, 25_000)
    balance(at(17, 9, 30), at(17, 16, 0), 20_000, 20_060, 25_000)
    seg(at(17, 18, 0), 1500, 20_060, 20_180, 4_000)                  # fast overnight push
    balance(at(17, 18, 25), at(18, 9, 30), 20_180, 20_240, 3_000)    # value builds higher
    v = 8_000 if case == "low_volume" else 26_000
    t = at(18, 9, 30)
    seg(t, 300, 20_200, 20_165, v, 0.4)
    seg(t + 300, 150, 20_165, 20_150, v / 2, 0.4)
    seg(t + 450, 150, 20_150, 20_160, v / 2, 0.6)
    seg(t + 600, 300, 20_160, 20_175, v, 0.6)
    seg(t + 900, 300, 20_175, 20_110, v, 0.3)                        # drops into the zone
    low = 20_070 if case == "breaks_886" else 20_095
    seg(t + 1200, 200, 20_110, low, v * 0.7, 0.2)                    # aggressive sellers...
    seg(t + 1400, 100, low, 20_118, v * 0.3, 0.7)                    # ...absorbed, flips up
    if case == "no_retest":
        seg(t + 1500, 600, 20_118, 20_235, v * 2, 0.9)
        return out
    seg(t + 1500, 120, 20_118, 20_105, v * 0.4, 0.2)                 # second attempt, higher
    seg(t + 1620, 180, 20_105, 20_150, v * 0.6, 0.9)                 # fails, buyers take over
    if case == "loss":
        seg(t + 1800, 300, 20_150, 20_085, v, 0.2)
        return out
    if case == "no_reclaim":
        seg(t + 1800, 150, 20_150, 20_190, v / 2, 0.8)
        seg(t + 1950, 150, 20_190, 20_160, v / 2, 0.5)
        seg(t + 2100, 300, 20_160, 20_100, v, 0.2)
        return out
    seg(t + 1800, 300, 20_150, 20_200, v, 0.8)
    seg(t + 2100, 300, 20_200, 20_245, v, 0.8)
    return out


def csv_ticks(path):
    cls = TickClassifier()
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            try:
                ts = float(row["ts"])
            except ValueError:
                dt = datetime.fromisoformat(row["ts"].replace("Z", "+00:00"))
                ts = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
            price = float(row["price"])
            if row.get("bid") and row.get("ask"):
                cls.quote(float(row["bid"]), float(row["ask"]))
            side = int(float(row["side"])) if row.get("side") else cls.side(price)
            yield ts, price, float(row["size"]), side


def bar_to_ticks(ts, o, h, l, c, vol, step=1.0, secs=60):
    """Approximate a 1-minute bar as a price path. Used only to warm up profiles."""
    path, prices = ([o, l, h, c] if c >= o else [o, h, l, c]), []
    for a, b in zip(path, path[1:]):
        n = max(1, int(abs(b - a) / step))
        prices += [a + (b - a) * i / n for i in range(n)]
    prices.append(c)
    for i, p in enumerate(prices):
        yield ts + secs * i / len(prices), p, vol / len(prices), 0


def run_live(args, cfg):
    from ib_async import IB, ContFuture, Future
    ib = IB()
    ib.connect(args.host, args.port, clientId=args.client_id)
    account = ib.managedAccounts()[0]
    paper_account = account.startswith("D")
    if args.execute and not paper_account and not args.real_money:
        ib.disconnect()
        raise SystemExit(f"{account} is a REAL account. Add --real-money if you truly intend this.")
    front = ib.qualifyContracts(ContFuture(cfg.symbol, "CME"))[0]
    contract = ib.qualifyContracts(Future(conId=front.conId, exchange="CME"))[0]
    if args.execute and any(p.contract.conId == contract.conId and p.position for p in ib.positions()):
        ib.disconnect()
        raise SystemExit("You already hold this contract. Flatten it first.")

    broker = IBKRBroker(cfg, ib, contract) if args.execute else PaperBroker(cfg)
    journal = args.journal or ("trades_ibkr.csv" if args.execute else "trades_simulated.csv")
    eng = Engine(cfg, broker, args.gamma_flip, args.call_wall, args.put_wall, journal)
    log(f"{contract.localSymbol} | account {account} | "
        + ("ORDERS ON, " + ("paper account" if paper_account else "REAL MONEY") if args.execute
           else "simulated fills only"))

    cls, queue = TickClassifier(), deque()

    def on_update(ticker):
        for t in ticker.tickByTicks:
            if hasattr(t, "bidPrice"):
                cls.quote(t.bidPrice, t.askPrice)
            else:
                queue.append((t.time.timestamp(), t.price, float(t.size), cls.side(t.price)))

    quotes = ib.reqTickByTickData(contract, "BidAsk")
    quotes.updateEvent += on_update
    log("Loading history...")
    hist = ib.reqHistoricalData(contract, "", "7 D", "1 min", "TRADES", useRTH=False, formatDate=2)
    if not hist:
        ib.disconnect()
        raise SystemExit("No historical data. Check your CME data subscription.")
    for b in hist:
        for tick in bar_to_ticks(b.date.timestamp(), b.open, b.high, b.low, b.close, b.volume):
            eng.on_tick(*tick, warmup=True)
    if os.path.exists(journal):
        with open(journal, newline="") as f:
            eng.restore([r for r in csv.DictReader(f)
                         if (datetime.fromisoformat(r["closed"]) + timedelta(hours=6)).date() == eng.day])
    eng.mark_gap()
    ib.sleep(16)                                      # IBKR: one tick request per 15 s
    trades = ib.reqTickByTickData(contract, "Last")
    if trades is not quotes:
        trades.updateEvent += on_update
    if eng.segment == "rth":
        eng.describe(clock.time())
    log("Live. Press Ctrl-C to stop (closes any open position).")

    last_tick, stale = clock.monotonic(), False
    try:
        while ib.isConnected():
            ib.sleep(0.02)
            if queue:
                last_tick, stale = clock.monotonic(), False
            elif not stale and clock.monotonic() - last_tick > 30:
                stale = True
                eng.mark_gap()
                log("No trades received for 30 s: current candle ignored.")
            while queue:
                eng.on_tick(*queue.popleft())
        log("DISCONNECTED. Any open position still has its stop and target at the broker. Check TWS.")
    except KeyboardInterrupt:
        if broker.pos and eng.bar and eng.bar.c:
            eng._record(broker.close(eng.bar.c, clock.time(), "manual stop"))
    finally:
        summary(eng.trades)
        ib.disconnect()


def main(argv=None):
    ap = argparse.ArgumentParser(description="Order-flow strategy bot for MNQ")
    ap.add_argument("mode", choices=["demo", "replay", "live"])
    ap.add_argument("--csv")
    ap.add_argument("--short", action="store_true", help="demo: show the short version")
    ap.add_argument("--gamma-flip", type=float)
    ap.add_argument("--call-wall", type=float)
    ap.add_argument("--put-wall", type=float)
    ap.add_argument("--news", nargs="*", default=[], metavar="HH:MM")
    ap.add_argument("--risk", type=float, default=Config.risk_usd, help="USD risked per trade")
    ap.add_argument("--journal", help="CSV file for closed trades")
    ap.add_argument("--execute", action="store_true", help="send orders to IBKR")
    ap.add_argument("--real-money", action="store_true")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=7497, help="7497 = TWS paper default")
    ap.add_argument("--client-id", type=int, default=17)
    args = ap.parse_args(argv)
    cfg = replace(Config(), risk_usd=args.risk, news=tuple(time.fromisoformat(n) for n in args.news))
    if args.mode == "live":
        return run_live(args, cfg)
    if args.mode == "replay" and not args.csv:
        ap.error("replay needs --csv")
    eng = Engine(cfg, PaperBroker(cfg), args.gamma_flip, args.call_wall, args.put_wall, args.journal)
    for tick in (demo_ticks(args.short) if args.mode == "demo" else csv_ticks(args.csv)):
        eng.on_tick(*tick)
    if eng.broker.pos:
        eng._record(eng.broker.close(tick[1], tick[0], "end of data"))
    summary(eng.trades)


if __name__ == "__main__":
    main()
