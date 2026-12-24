"""Order flow estimated from recorded Kite prices, ported from the MNQ order-flow bot.

    python orderflow.py                 check the newest recorded day
    python orderflow.py 2026-12-28      check one day

IMPORTANT: Kite sends price snapshots, not every trade. All volume between two snapshots
is given to one side, so delta and imbalances here are ESTIMATES. Nothing in this file
affects trading or the backtest yet.

Written once for longs. For shorts, use the same rules on bar.mirror().
"""
import argparse
import csv
import gzip
import re
import zlib
from collections import namedtuple

import settings

OPEN = 555                                            # 09:15
GAP_MS = 15_000                                       # silence from ALL stocks = lost connection
FIELDS = (["received_ms", "symbol", "exchange_ts", "trade_ts", "price", "last_qty", "volume",
           "total_buy_qty", "total_sell_qty"]
          + [f"{side}{i}_{x}" for side in ("bid", "ask") for i in range(1, 6)
             for x in ("price", "qty", "orders")])

# m = minute of the day, side: 1 buyer, -1 seller, 0 unknown. gap = some data before it was lost
Tick = namedtuple("Tick", "symbol m price size side gap")


def minute_of(ts):
    """Minutes since midnight in India, from epoch seconds."""
    return (int(ts) + 19800) % 86400 // 60


class TickClassifier:
    """Was the aggressor a buyer (+1) or a seller (-1)?"""

    def __init__(self):
        self.bid = self.ask = self.last = None
        self.prev_side = 0

    def quote(self, bid, ask):
        """The best prices BEFORE the next trade. Zero means that side is empty."""
        self.bid, self.ask = bid or None, ask or None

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


class FlowBar:
    """Candle plus footprint: aggressive sell and buy volume in every price row."""

    def __init__(self, m, row, partial=False):
        self.m, self.row, self.partial = m, row, partial
        self.o = self.h = self.l = self.c = None
        self.v = self.delta = self.unknown = 0.0
        self.fp = {}                                  # row number -> [sell, buy]

    def add(self, price, size, side):
        if self.o is None:
            self.o = self.h = self.l = price
        self.h, self.l, self.c = max(self.h, price), min(self.l, price), price
        self.v += size
        self.delta += side * size
        cell = self.fp.setdefault(round(price / self.row), [0.0, 0.0])
        if side == 0:                                 # unknown aggressor: split it
            self.unknown += size
            cell[0] += size / 2
            cell[1] += size / 2
        else:
            cell[side > 0] += size

    def mirror(self):
        b = FlowBar(self.m, self.row, self.partial)
        b.o, b.h, b.l, b.c = -self.o, -self.l, -self.h, -self.c
        b.v, b.delta, b.unknown = self.v, -self.delta, self.unknown
        b.fp = {-k: [buy, sell] for k, (sell, buy) in self.fp.items()}
        return b

    def poc(self):
        return max(self.fp, key=lambda k: sum(self.fp[k])) * self.row

    def low_extreme(self, frac):
        """(volume, delta) traded in the lowest `frac` of the candle."""
        top = self.l + frac * (self.h - self.l)
        cells = [c for k, c in self.fp.items() if k * self.row <= top]
        sell, buy = sum(c[0] for c in cells), sum(c[1] for c in cells)
        return sell + buy, buy - sell

    def buy_imbalances(self, ratio, min_vol):
        """Diagonal imbalances: buyers in a row vs sellers one row below."""
        return sum(1 for k, (_, b) in self.fp.items()
                   if b >= min_vol and b >= ratio * max(self.fp.get(k - 1, (0, 0))[0], 1))


# -- the video's rules -------------------------------------------------------- #
def absorbed(bar, strategy, flow):
    """Heavy, aggressive selling at the candle's low that got no result."""
    if bar.partial or not bar.v:
        return False
    vol, delta = bar.low_extreme(strategy.extreme_frac)
    return (vol >= strategy.extreme_vol_share * bar.v
            and delta <= flow.extreme_delta * vol
            and bar.poc() <= (bar.h + bar.l) / 2)


def buyers_took_over(since_low, candle_volume, flow):
    """After the second push fails: net buying with strong imbalances since that low."""
    return (since_low.delta > 0
            and since_low.buy_imbalances(flow.imbalance_ratio,
                                         flow.imbalance_min_share * candle_volume)
            >= flow.min_imbalances)


def effort_result(bar, prev, entry, value_low, reclaimed):
    """Manage an open trade. Returns (what to do, whether price has regained value).

    "exit" or "breakeven" when buyers push without result, "trail" when they succeed.
    """
    effort, progress = bar.delta > 0, bar.c > prev.c
    reclaimed = reclaimed or bar.c > value_low
    if effort and not reclaimed and (bar.h >= value_low or not progress):
        return ("breakeven" if bar.c > entry else "exit"), reclaimed
    if effort and progress and reclaimed:
        return "trail", reclaimed
    return None, reclaimed


# -- recordings ---------------------------------------------------------------- #
def tick_folder(cfg):
    return cfg.data.data_dir / "ticks"


def day_files(cfg, day):
    """A day has one file per program start: DAY.1.csv.gz, DAY.2.csv.gz, ..."""
    return sorted(tick_folder(cfg).glob(f"{day}.*.csv.gz"), key=lambda p: int(p.name.split(".")[1]))


def read_rows(path):
    """Rows of one file. A file cut off by a crash gives everything before the damage."""
    with gzip.open(path, "rt", newline="") as f:
        try:
            for r in csv.DictReader(f):
                if None in r.values():
                    return
                yield r
        except (EOFError, zlib.error, gzip.BadGzipFile):
            return


def ticks(paths):
    """Turn snapshots into trades: size is the rise in the day's volume."""
    flow, volume, waiting, last = {}, {}, set(), None
    for path in paths:
        last = None                                   # the program restarted: data was lost
        for r in read_rows(path):
            sym, now, price = r["symbol"], int(r["received_ms"]), float(r["price"])
            m, total = minute_of(r["trade_ts"]), int(r["volume"])
            if last is None or now - last > GAP_MS:
                waiting = set(flow)                   # every stock may have missed trades
            last = now
            c = flow.get(sym)
            size = total - volume.get(sym, 0)
            if c is None:
                c = flow[sym] = TickClassifier()
                gap = True                            # joined late: size covers the whole day
                size = 0
                if m >= OPEN:
                    waiting.add(sym)
            else:
                gap = sym in waiting
            if m >= OPEN and size > 0:
                side = c.side(price)
                yield Tick(sym, m, price, size, 0 if gap else side, gap)
                waiting.discard(sym)
            volume[sym] = max(total, volume.get(sym, 0))
            c.quote(float(r["bid1_price"]), float(r["ask1_price"]))


def flow_bars(trades, flow, minutes=5):
    """{symbol: [FlowBar]}"""
    out = {}
    for t in trades:
        bars = out.setdefault(t.symbol, [])
        start = t.m - t.m % minutes
        if t.gap and bars:                            # the loss may have begun in this candle
            bars[-1].partial = True
        if not bars or start > bars[-1].m:
            row = bars[-1].row if bars else max(0.05, round(t.price * flow.row_pct / 5) * 0.05)
            bars.append(FlowBar(start, row))
        if t.gap:
            bars[-1].partial = True
        bars[-1].add(t.price, t.size, t.side)
    return out


def report(cfg, day):
    paths = day_files(cfg, day)
    if not paths:
        raise SystemExit(f"Nothing recorded for {day}.")
    print(f"{day}: {len(paths)} file(s). Buyer/seller split is an estimate.\n")
    print(f"{'Stock':<14}{'Candles':>8}{'Damaged':>9}{'Unclear':>9}{'Delta':>8}  Absorption candles")
    for sym, bars in sorted(flow_bars(ticks(paths), cfg.orderflow).items()):
        total = sum(b.v for b in bars)
        found = [f"{b.m // 60:02d}:{b.m % 60:02d} {name}" for b in bars
                 for name, x in (("sellers", b), ("buyers", b.mirror()))
                 if absorbed(x, cfg.strategy, cfg.orderflow)]
        print(f"{sym:<14}{len(bars):>8}{sum(b.partial for b in bars):>9}"
              f"{sum(b.unknown for b in bars) / total:>9.0%}{sum(b.delta for b in bars) / total:>+8.0%}"
              f"  {', '.join(found[:6])}{' ...' if len(found) > 6 else ''}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("day", nargs="?", help="YYYY-MM-DD (default: the newest)")
    args = ap.parse_args()
    cfg = settings.load()
    days = sorted({p.name[:10] for p in tick_folder(cfg).glob("*.csv.gz")})
    if args.day and not re.fullmatch(r"\d{4}-\d\d-\d\d", args.day):
        raise SystemExit("Write the day as YYYY-MM-DD.")
    if not args.day and not days:
        raise SystemExit("Nothing recorded yet. Run: python recorder.py")
    report(cfg, args.day or days[-1])


if __name__ == "__main__":
    main()
