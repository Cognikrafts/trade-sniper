"""The video's rules on closed candles: swings, BOS, ChoCH, fair value gaps, the trend line.

Shared by feasibility_check.py and rce_backtest.py, so both see the same setups.
d is the direction: 1 for longs, -1 for shorts.
"""
import sys
from pathlib import Path

NSE = Path(__file__).resolve().parent.parent / "nse-intraday"
sys.dont_write_bytecode = True
sys.path.insert(0, str(NSE))
import settings                                      # noqa: E402
from backtest import load_month                      # noqa: E402

WARM = 5                                             # prior sessions fed in before a month


class Structure:
    """Swings, BOS and ChoCH from closed bars. A swing is known only k bars after it."""

    def __init__(self, k):
        self.k, self.bars = k, []
        self.sh = self.sl = None                     # unbroken levels
        self.highs, self.lows = [], []               # confirmed (index, price)
        self.trend, self.confirmed = 0, False

    def add(self, h, l, c):
        b, k = self.bars, self.k
        b.append((h, l))
        i = len(b) - 1 - k
        if i >= k:
            w = b[i - k:]
            if b[i][0] == max(x[0] for x in w):
                self.highs.append((i, b[i][0])); self.sh = b[i][0]
            if b[i][1] == min(x[1] for x in w):
                self.lows.append((i, b[i][1])); self.sl = b[i][1]
        for d, lvl in ((1, self.sh), (-1, self.sl)):
            if lvl is not None and (c - lvl) * d > 0:
                kind = "BOS" if self.trend == d else "CHOCH"
                self.confirmed = kind == "BOS"
                self.trend = d
                if d > 0: self.sh = None
                else: self.sl = None
                return kind, d
        return None


def find(days, k15=2, k1=3, impulse=1.5, bos=None):
    """days = [(date, candles)] in order. Returns one dict per 1-minute ChoCH.

    Pass a set as `bos` to also collect every one-minute BOS as (date, minute, direction).
    """
    s15, s1 = Structure(k15), Structure(k1)
    gaps15, out, waiting = [], [], []
    m1, n = [], -1                                   # all 1m candles, running index
    for date, candles in days:
        bar, b15 = [], []
        first = n + 1
        for c in candles:
            if bar and bar[0].m // 15 != c.m // 15:
                b15.append(close15(bar, s15, gaps15, b15)); bar = []
            n += 1
            m1.append(c); bar.append(c)
            for g in gaps15:                         # a gap is used up once its midpoint trades
                if g[2] and c.l <= g[1] <= c.h: g[2] = False
            ev = s1.add(c.h, c.l, c.c)
            if ev and ev[0] == "BOS" and bos is not None:
                bos.add((date, c.m, ev[1]))
            if ev and ev[0] == "CHOCH":
                waiting = [(n, ev[1], s15.trend, s15.confirmed)]
            for w in list(waiting):
                i, d, t15, conf = w
                j = gap_in(m1, max(first + 2, i - 2 if n == i else n), n, d, impulse, first)
                if j is not None:
                    out.append(describe(date, c.m, i, j, n, d, t15, conf, m1, s1, gaps15))
                    waiting.remove(w)
                elif n >= i + 2:
                    out.append({"date": date, "m": c.m, "d": d, "t15": t15, "conf": conf, "fvg": False})
                    waiting.remove(w)
        if bar: b15.append(close15(bar, s15, gaps15, b15))
        waiting = []
    return out


def close15(bar, s15, gaps15, b15):
    h, l, c = max(x.h for x in bar), min(x.l for x in bar), bar[-1].c
    s15.add(h, l, c)
    if len(b15) >= 2:                                # same session only: overnight gaps excluded
        a = b15[-2]
        if l > a[0]: gaps15.append([1, (l + a[0]) / 2, True])
        elif h < a[1]: gaps15.append([-1, (h + a[1]) / 2, True])
    return h, l, c


def gap_in(m1, lo, hi, d, impulse, first):
    for j in range(hi, lo - 1, -1):
        a, b, c = m1[j - 2], m1[j - 1], m1[j]
        if (d > 0 and c.l > a.h) or (d < 0 and c.h < a.l):
            prev = m1[max(first, j - 21):j - 1]
            if len(prev) >= 5 and b.h - b.l >= impulse * sum(x.h - x.l for x in prev) / len(prev):
                return j
    return None


def describe(date, minute, i, j, n, d, t15, conf, m1, s1, gaps15):
    a, c = m1[j - 2], m1[j]
    entry = (a.h + c.l) / 2 if d > 0 else (a.l + c.h) / 2
    far = a.h if d > 0 else a.l
    r = {"date": date, "m": minute, "d": d, "t15": t15, "conf": conf, "fvg": True,
         "entry": entry, "n": n, "line": None, "stop_line": None}
    # trend line ("liquidity inflection level"): last two swings on the side that broke
    piv = [p for p in (s1.highs if d > 0 else s1.lows) if p[0] < i][-2:]
    if len(piv) == 2 and (piv[0][1] - piv[1][1]) * d > 0:     # falling highs / rising lows
        (x0, y0), (x1, y1) = piv
        line = y1 + (y1 - y0) / (x1 - x0) * (n - x1)
        r["line"] = line
        r["broke_line"] = (m1[n].c - line) * d > 0
        if (entry - line) * d > 0: r["stop_line"] = line
    r["stop_gap"] = far
    opp = [p for p in (s1.lows if d > 0 else s1.highs)][-1:]
    r["stop_swing"] = opp[0][1] if opp and (entry - opp[0][1]) * d > 0 else None
    tg = [g[1] for g in gaps15 if g[2] and (g[1] - entry) * d > 0]
    r["target"] = min(tg, key=lambda x: abs(x - entry)) if tg else None
    r["targets"] = tg
    return r


def load(cfg, sym, month):
    before, now = load_month(cfg, sym, settings.shift_month(month, -1)), load_month(cfg, sym, month)
    if not before or not now: return None
    return [(x, before[x]) for x in sorted(before)[-WARM:]] + [(x, now[x]) for x in sorted(now)]
