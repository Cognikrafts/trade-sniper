"""Trading rules, adapted from orderflow_bot.py to one-minute candles.

Written once for longs. Shorts use the same code on mirrored (negated) prices.
Candles cannot show who was the aggressor, so the original's delta and 400%
imbalance checks, and its delta-based early exit, are left out.
"""
import math
from collections import defaultdict, namedtuple
from statistics import mean, median

Candle = namedtuple("Candle", "m o h l c v")          # m = minutes since midnight, IST
Value = namedtuple("Value", "val poc vah")
Signal = namedtuple("Signal", "side stop target")     # real prices
# value and before are mirrored for shorts. before = the previous session's candles, or empty
Context = namedtuple("Context", "side value adr slot_volume before", defaults=[()])


def mirror(c):
    return Candle(c.m, -c.o, -c.l, -c.h, -c.c, c.v)


def merge(candles):
    return Candle(candles[0].m, candles[0].o, max(c.h for c in candles),
                  min(c.l for c in candles), candles[-1].c, sum(c.v for c in candles))


def profile(candles, row):
    """Volume by price row, spreading each candle evenly over its range."""
    out = defaultdict(float)
    for c in candles:
        a, b = math.floor(c.l / row), math.floor(c.h / row)
        for k in range(a, b + 1):
            out[k] += c.v / (b - a + 1)
    return out


def value_area(candles, pct):
    """Expand from the most-traded price until `pct` of the volume is covered."""
    row = candles[-1].c * 0.0005
    prof = profile(candles, row)
    lo = hi = poc = max(prof, key=prof.get)
    kmin, kmax = min(prof), max(prof)
    need, got = pct * sum(prof.values()), prof[poc]
    while got < need and (lo > kmin or hi < kmax):
        up = prof.get(hi + 1, 0.0) if hi < kmax else -1.0
        dn = prof.get(lo - 1, 0.0) if lo > kmin else -1.0
        if up >= dn:
            hi, got = hi + 1, got + up
        else:
            lo, got = lo - 1, got + dn
    return Value(lo * row, (poc + 0.5) * row, (hi + 1) * row)


def make_context(days, s):
    """Direction and normal activity from PRIOR days only. None = no trade today."""
    if len(days) < s.history_days:
        return None
    days = days[-s.history_days:]
    a, b = value_area(days[-2], s.value_area), value_area(days[-1], s.value_area)
    if b.val > a.val and b.vah > a.vah:
        side = 1
    elif b.val < a.val and b.vah < a.vah:
        side, b = -1, Value(-b.vah, -b.poc, -b.val)
    else:
        return None
    slots = defaultdict(list)
    for day in days:
        total = defaultdict(float)
        for c in day:
            total[c.m // 5] += c.v
        for k, v in total.items():
            slots[k].append(v)
    adr = mean(max(c.h for c in d) - min(c.l for c in d) for d in days)
    before = ()
    if s.leg_start == "previous":                             # minutes before midnight are negative
        before = tuple((c if side > 0 else mirror(c))._replace(m=c.m - 1440) for c in days[-1])
    return Context(side, b, adr, {k: median(v) for k, v in slots.items()}, before)


class Setup:
    """Follows one stock for one day. Feed it each closed minute candle in order."""

    def __init__(self, ctx, s):
        self.ctx, self.s = ctx, s
        self.run_min, self.hi, self.lo = math.inf, -math.inf, None
        self.top = self.bottom = self.hi_m = self.touch_m = None
        self.dead = False
        self.five, self.bars = [], []
        self.reset()
        for c in ctx.before:                                  # the move may begin in this session,
            self._track(c)                                    # but a setup can only confirm today
            if self.five and self.five[0].m // 5 != c.m // 5:
                self.bars.append(merge(self.five))
                self.five = []
            self.five.append(c)
        if self.five:
            self.bars.append(merge(self.five))
            self.five = []

    def reset(self):
        self.absorb = self.retest = None
        self.retest_count = 0

    def on_minute(self, candle):
        """Return a Signal if this candle completes the setup, else None."""
        c = candle if self.ctx.side > 0 else mirror(candle)
        if self.five and self.five[0].m // 5 != c.m // 5:     # missing minute at the boundary
            self._close_bar()
        self._track(c)
        signal = self._retest(c) if self.absorb else None
        self.five.append(c)
        if c.m % 5 == 4:
            self._close_bar()
        return signal

    def _track(self, c):
        """The leg (today's, or since the previous session), pullback zone and invalidation."""
        self.run_min = min(self.run_min, c.l)
        if c.h > self.hi:                                     # new extreme = new leg
            self.hi, self.lo, self.hi_m = c.h, self.run_min, c.m
            leg = self.hi - self.lo
            self.top = self.hi - self.s.fib_top * leg
            self.bottom = self.hi - self.s.fib_bottom * leg
            self.touch_m, self.dead = None, False
            self.reset()
            return
        if self.touch_m is None and c.l <= self.top:
            self.touch_m = c.m
        if not self.dead and c.l < self.bottom:
            self.dead = True
            self.reset()

    def _in_zone(self, low):
        if self.touch_m is None:                              # no pullback since the latest high
            return False
        if self.dead or self.hi - self.lo < self.s.min_leg_range * self.ctx.adr:
            return False
        v = self.ctx.value
        outside = self.top < v.val
        if self.s.zone_location == "outside":
            outside = outside or self.bottom > v.vah
        return outside and self.bottom <= low <= self.top

    def _internal_swing(self):
        """A swing low between the leg's high and the first touch of the zone."""
        lows = [b.l for b in self.bars
                if b.m // 5 >= self.hi_m // 5 and b.m // 5 <= self.touch_m // 5]
        return any(lows[i - 1] > lows[i] < lows[i + 1] for i in range(1, len(lows) - 1))

    def _close_bar(self):
        parts, self.five = self.five, []
        bar = merge(parts)
        self.bars.append(bar)
        if self.absorb:
            self.retest_count += 1
            self.retest = None
            if self.retest_count >= self.s.retest_bars:
                self.reset()
            return
        if len(parts) == 5 and self._in_zone(bar.l) and self._rejected(bar, parts):
            self.absorb = bar

    def _rejected(self, bar, parts):
        """Busy candle, heavy trade at its low, and it closed up."""
        normal = self.ctx.slot_volume.get(bar.m // 5)
        if not normal or bar.v < self.s.min_volume_ratio * normal or bar.c <= bar.o:
            return False
        if not self._internal_swing():
            return False
        row = (bar.h - bar.l) / 30
        prof = profile(parts, row)
        edge = bar.l + self.s.extreme_frac * (bar.h - bar.l)
        at_low = sum(v for k, v in prof.items() if (k + 0.5) * row <= edge)
        poc = (max(prof, key=prof.get) + 0.5) * row
        return at_low >= self.s.extreme_vol_share * bar.v and poc <= (bar.h + bar.l) / 2

    def _retest(self, c):
        """A second push down that holds above the first low, then turns up."""
        if c.l <= self.absorb.l:
            self.reset()
            return None
        if self.retest is None:
            self.retest = [c.o, c.l]
        self.retest[1] = min(self.retest[1], c.l)
        start, low = self.retest
        if c.c > start and c.c > c.o and start - low >= self.s.min_pullback_range * self.ctx.adr:
            buffer, side = self.s.buffer_range * self.ctx.adr, self.ctx.side
            signal = Signal(side, side * (self.absorb.l - buffer), side * (self.hi - buffer))
            self.reset()
            return signal
        return None
