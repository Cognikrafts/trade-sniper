"""Does the priority equation (steps/dividend_picks.py, README "The priority equation") sort dividend stocks usefully?

    Priority = Fundamentals^0.40 x FD^0.30 x Valuation^0.15 x Part price^0.15        each 0-100, weights fixed before the first run

Only three of the four factors can be tested: old company accounts as they looked at the time are not available, so Fundamentals is
left out and the other weights are rescaled. Valuation here is the yield half only (no old P/E). Prices and dividends are the saved
Yahoo copies from 2010 used by dividend_timing_test.py. Every value uses only what was known on the date.

Each quarter-end 2015-2025 the payers (5 unbroken years, safe yield 2%+, as in the real screen) are split into thirds by priority.
Compared with the same quarter's others: return of the next 12 months, dividends of the next 5 years per Rs 100 paid, and cuts.
Result of the first run: a high part-price factor (deeper under the high) went with twice as many dividend cuts, in all 11 years.
So the step uses part price only to decide WHEN to buy. "used" below is what the step ranks by: the same weights without that factor.

Second round, also fixed before its first run:
    Market         6-month return minus the Nifty's: 100 when level or better, 0 when 30 points worse (a falling knife)
    Total return   yield + own 5-year dividend growth (0 when unknown, at most 12%): 0 at the FD's 7%, 100 at 17%
    "new"          FD^0.15 x Total return^0.20 x Valuation^0.10 x Market^0.15 (with Fundamentals^0.40, which cannot be tested)
Outcome: Market went with fewer dividend cuts and was adopted; Total return did not find higher returns and was not. The step ranks by
"used+market" (style income) or "growth" (style growth), as set in config/dividend.yaml. "growth" has FD weight 0.10 instead of 0.30, added after that run to show the trade-off.
More results: total gain after 5 years, how often it beat an FD left to grow at 7%, and the worst drop in the first 6 months.

Third question: among good-value stocks (yield at or over its 5-year median) 15%+ under their high, top half of the quarter by "growth":
does it matter whether the price is within 10% of the 52-week low (the ACCUMULATE list) or not (the STRONG list)?

Fourth question, for the shortlist: in the top half by "growth", does leaving out stocks whose dividend just fell 20%+ (dividend_drop) help?

Known bias: today's index members only.

    cd data && python ../tools/dividend_priority_test.py
"""
import math
import sys
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
import pandas as pd

sys.path[:0] = [str(Path(__file__).resolve().parents[1] / "steps"), str(Path(__file__).resolve().parent)]
import dividend_data as D  # noqa: E402
import dividend_picks as P  # noqa: E402
from dividend_timing_test import nifty_falling, yahoo  # noqa: E402

FD, CAP, YEARS, FULL_FALL = 7, 8, 10, 35
WEIGHTS = {"fd": 0.30, "valuation": 0.15, "part": 0.15}
NEW = {"fd": 0.15, "total": 0.20, "valuation": 0.10, "market": 0.15}


def factors(close, divs, t, nifty):
    c = close[close.index <= t]
    if len(c) < 1250 or P.years_paid(divs, t) < 5:
        return None
    px, dps = float(c.iloc[-1]), P.safe_dps(divs, t)
    y = dps / px * 100
    if y < 2:
        return None
    old = P.safe_dps(divs, t - pd.DateOffset(years=5))
    own = ((dps / old) ** 0.2 - 1) * 100 if old > 0 else 0.0
    g, ago = min(own, CAP), t - pd.DateOffset(months=6)
    behind = (px / float(c.asof(ago)) - float(nifty.asof(t)) / float(nifty.asof(ago))) * 100
    past = [P.safe_dps(divs, d) / float(c.asof(d)) * 100 for d in pd.date_range(end=t, periods=20, freq="QE")]
    rel = y / np.median(past)
    top = min(float(c.tail(250).max()), px * rel / 0.85)                   # px * rel = price at the usual yield = buy_below
    return {"fell": P.dividend_drop(divs, t) >= 20, "fd": 100 * min(1, sum(y * (1 + g / 100) ** k for k in range(1, YEARS + 1)) / (FD * YEARS)),
            "valuation": float(np.interp(rel, [0.7, 1, 1.3], [0, 50, 100])),
            "market": float(np.interp(behind, [-30, 0], [0, 100])), "total": float(np.interp(y + min(own, 12), [FD, FD + 10], [0, 100])),
            "near": px <= 1.10 * float(c.tail(250).min()), "value": rel >= 1,
            "fall": max(0, 1 - px / float(c.tail(250).max())) * 100,
            "part": 100 * min(1, max(0, 1 - px / top) * 100 / FULL_FALL)}


def mix(f, names, w=WEIGHTS):
    return math.prod(max(f[k], 10) ** (w[k] / sum(w[n] for n in names)) for k in names)


def one_stock(item):
    s, (c, d), nifty = item
    rows = []
    if len(d) >= 5:
        for t in pd.date_range("2015-03-31", "2025-12-24", freq="QE"):
            f = factors(c, d, t, nifty)
            if f is None:
                continue
            px, paid = float(c.asof(t)), lambda years: float(d[(d.index > t) & (d.index <= t + pd.DateOffset(years=years))].sum())
            end = t + pd.DateOffset(years=1)
            rows.append({"s": s, "t": t, **f, "priority": mix(f, WEIGHTS), "used": mix(f, ("fd", "valuation")), "new": mix(f, NEW, NEW),
                         "used+market": mix(f, ("fd", "valuation", "market"), {**WEIGHTS, "market": 0.15}),
                         "growth": mix(f, ("fd", "valuation", "market"), {"fd": 0.10, "valuation": 0.15, "market": 0.15}),
                         "falling": bool(nifty_falling(nifty[nifty.index <= t]).iloc[-1]),
                         "fwd": (float(c.asof(end)) + paid(1)) / px * 100 - 100 if c.index[-1] >= end - pd.Timedelta(days=7) else np.nan,
                         "drop": min(0.0, float(c[(c.index > t) & (c.index <= t + pd.DateOffset(months=6))].min()) / px * 100 - 100),
                         "gain5": (float(c.asof(t + pd.DateOffset(years=5))) + paid(5)) / px * 100 - 100 if c.index[-1] >= t + pd.DateOffset(years=5) else np.nan,
                         "div5": paid(5) / px * 100 if c.index[-1] >= t + pd.DateOffset(years=5) else np.nan,
                         "cut": paid(1) < 0.8 * P.safe_dps(d, t)})
    return rows


def show(r, col, results=("fwd", "gain5", "div5", "cut", "drop")):
    r = r.assign(third=r.groupby("t")[col].transform(lambda v: pd.qcut(v.rank(method="first"), 3, labels=False) if len(v) >= 9 else np.nan)).dropna(subset=["third"])
    print(f"\nby {col}")
    print(r.groupby("third").agg(n=("fwd", "size"), return_12m=("fwd", "median"), lost_money=("fwd", lambda v: (v.dropna() < 0).mean()),
                                 gain_5y=("gain5", "median"), beat_fd_5y=("gain5", lambda v: (v.dropna() > 1.07 ** 5 * 100 - 100).mean()),
                                 dividends_5y=("div5", "median"), cut=("cut", "mean"), drop_6m=("drop", "median"),
                                 drop_over_20=("drop", lambda v: (v < -20).mean())).rename({0: "low", 1: "middle", 2: "high"}).round(2).to_string())
    for what in results:
        m = r.dropna(subset=[what]).astype({what: float}).pivot_table(index="t", columns="third", values=what, aggfunc="mean")
        e = (m[2] - m[0]).groupby(m.index.year).mean()
        print(f"  high minus low, {what}: {e.mean():+.2f}, higher in {(e > 0).sum()} of {len(e)} years, t {e.mean() / (e.std(ddof=1) / math.sqrt(len(e))):.1f}")


def main():
    nifty = yahoo(["NIFTYBEES"])["NIFTYBEES"][0]
    with ProcessPoolExecutor(4) as ex:
        jobs = [(s, x, nifty) for s, x in yahoo(sorted(D.universe())).items() if len(x[1]) >= 5]
        r = pd.DataFrame([x for rows in ex.map(one_stock, jobs, chunksize=20) for x in rows])
    print(f"{len(r)} stock-quarters, {r['s'].nunique()} stocks, about {r.groupby('t').size().median():.0f} a quarter")
    for col in ("priority", "used", "new", "used+market", "growth", *WEIGHTS, "total", "market"):
        show(r, col)
    fell = r[r["fall"] >= 15]
    print(f"\n=== only stocks 15%+ under their high, where the plan buys: {len(fell)} ===")
    for col in ("used", "new", "used+market", "growth", "total", "market"):
        show(fell, col)
    print("\n=== the market itself: is the Nifty falling on the day (under its 200-day average and lower than 3 months ago)? ===")
    print(fell.groupby("falling").agg(quarters=("t", "nunique"), n=("fwd", "size"), return_12m=("fwd", "median"), lost_money=("fwd", lambda v: (v.dropna() < 0).mean()),
                                      gain_5y=("gain5", "median"), cut=("cut", "mean"), drop_6m=("drop", "median")).round(2).to_string())
    lists(r)
    fallen_dividend(r)


def fallen_dividend(r):
    g = r[r["growth"] >= r.groupby("t")["growth"].transform("median")]
    print(f"\n=== dividend just fell 20%+: top half by growth, {len(g)} ===")
    print(g.groupby("fell").agg(quarters=("t", "nunique"), n=("fwd", "size"), return_12m=("fwd", "median"), gain_5y=("gain5", "median"),
                                dividends_5y=("div5", "median"), cut=("cut", "mean")).round(2).to_string())
    for what in ("fwd", "gain5", "div5", "cut"):
        m = g.dropna(subset=[what]).astype({what: float}).pivot_table(index="t", columns="fell", values=what, aggfunc="mean").dropna()
        e = (m[True] - m[False]).groupby(m.index.year).mean()
        print(f"  fell minus not, {what}: {e.mean():+.2f}, higher in {(e > 0).sum()} of {len(e)} years, t {e.mean() / (e.std(ddof=1) / math.sqrt(len(e))):.1f}")


def lists(r):
    g = r[r["value"] & (r["fall"] >= 15)]
    g = g[g["growth"] >= g.groupby("t")["growth"].transform("median")]
    print(f"\n=== near the 52-week low or not: {len(g)} good-value stocks 15%+ under their high, top half by growth ===")
    print(g.groupby("near").agg(quarters=("t", "nunique"), n=("fwd", "size"), return_12m=("fwd", "median"), lost_money=("fwd", lambda v: (v.dropna() < 0).mean()),
                                gain_5y=("gain5", "median"), beat_fd_5y=("gain5", lambda v: (v.dropna() > 1.07 ** 5 * 100 - 100).mean()),
                                cut=("cut", "mean"), drop_6m=("drop", "median"), drop_over_20=("drop", lambda v: (v < -20).mean())).round(2).to_string())
    for what in ("fwd", "gain5", "cut", "drop"):
        m = g.dropna(subset=[what]).astype({what: float}).pivot_table(index="t", columns="near", values=what, aggfunc="mean").dropna()
        e = (m[False] - m[True]).groupby(m.index.year).mean()
        print(f"  not near minus near, {what}: {e.mean():+.2f}, higher in {(e > 0).sum()} of {len(e)} years, t {e.mean() / (e.std(ddof=1) / math.sqrt(len(e))):.1f}")


if __name__ == "__main__":
    main()
