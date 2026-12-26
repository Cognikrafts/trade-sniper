"""Does "buy when the yield is above its own 5-year median" work? Point-in-time test on Yahoo prices and dividends.

Every month-end, each stock with 5+ years of dividends and a safe yield of 2%+ is put in one of two groups: yield at or
above its own trailing 5-year median (CHEAP), or below it (DEAR). Compared: total return over the next 12 months, and
whether the dividend was cut. Only the timing rule is tested; the fundamentals gates are not, because the saved
Tapetide statements are restated and would leak the future.

Yahoo is used here (not in the pipeline) because it goes back to 2010; Tapetide's dividends start in 2018.

Second question, same data: does it help to buy within NEAR_LOW_PCT of the 52-week low? 10% was fixed before the first run.

Third question: near the low, does it help to wait until the stock has settled, and to go slow while the Nifty falls?
SETTLED = the 52-week low is 10+ sessions old and the price is above its 20-day average. NIFTY FALLING = below its 200-day
average and lower than 63 sessions ago. Both were fixed before the first run. "Drop" is how far the price fell below the
purchase price at its worst in the next 6 months: that is the falling knife.

Known bias: the list is TODAY'S index members, so companies that failed or shrank are missing from both groups. How
far that moves the gap between them is not known.

    cd data && python ../tools/dividend_timing_test.py
"""
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

import numpy as np
import pandas as pd
import requests
import urllib3.util.connection
import yaml

PKG = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PKG / "steps"))
import dividend_data as D  # noqa: E402
import dividend_picks as P  # noqa: E402

cfg = yaml.safe_load((PKG / "config" / "dividend.yaml").read_text(encoding="utf-8"))
NEAR_LOW_PCT = 10
YAHOO_DIR = Path(".pipeline") / "cache" / "yahoo"
urllib3.util.connection.HAS_IPV6 = False                # Yahoo's IPv6 addresses hang on some networks


def parse_chart(payload):
    """(daily close, dividends by ex-date). Yahoo restates both for splits and bonuses."""
    r = payload["chart"]["result"][0]

    def day(ts):
        return pd.to_datetime(ts, unit="s", utc=True).tz_convert("Asia/Kolkata").tz_localize(None).normalize()
    close = pd.Series(r["indicators"]["quote"][0]["close"], index=day(r["timestamp"]), dtype=float).dropna()
    close = close[~close.index.duplicated(keep="last")]
    ev = list(((r.get("events") or {}).get("dividends") or {}).values())
    if not ev:
        return close, pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    divs = pd.Series([v["amount"] for v in ev], index=day([v["date"] for v in ev]), dtype=float)
    return close, divs.groupby(level=0).sum().sort_index()


def _pack(close, divs):
    enc = lambda s: {"d": [d.strftime("%Y-%m-%d") for d in s.index], "v": [round(float(v), 4) for v in s]}
    return json.dumps({"close": enc(close), "divs": enc(divs)}, separators=(",", ":"))


def _unpack(text):
    p = json.loads(text)
    return tuple(pd.Series(p[k]["v"], index=pd.DatetimeIndex(p[k]["d"]), dtype=float) for k in ("close", "divs"))


def _yahoo_one(session, sym):
    f = YAHOO_DIR / f"{sym}.json"
    if f.exists() and time.time() - f.stat().st_mtime < 30 * 86400:
        return sym, _unpack(f.read_text(encoding="utf-8"))
    params = {"period1": int(pd.Timestamp("2010-01-01").timestamp()), "period2": int(time.time()),
              "interval": "1d", "events": "div,splits"}
    old = _unpack(f.read_text(encoding="utf-8")) if f.exists() else None      # better than nothing; its date is reported
    for attempt in range(3):
        try:
            r = session.get(f"https://query2.finance.yahoo.com/v8/finance/chart/{quote(sym)}.NS", timeout=10,
                            params=params)
        except requests.RequestException:
            continue
        if r.status_code == 200:
            try:
                data = parse_chart(r.json())
            except (TypeError, KeyError, IndexError, ValueError):
                return sym, old
            f.write_text(_pack(*data), encoding="utf-8")
            return sym, data
        if r.status_code != 429:
            break
        time.sleep(5 * (attempt + 1))
    return sym, old


def yahoo(symbols):
    """{symbol: (close, dividends)}; symbols without an answer are logged and left out."""
    YAHOO_DIR.mkdir(parents=True, exist_ok=True)
    s = requests.Session()
    s.headers["User-Agent"] = "Mozilla/5.0"
    with ThreadPoolExecutor(4) as ex:
        got = dict(ex.map(lambda x: _yahoo_one(s, x), symbols))
    missing = [k for k, v in got.items() if v is None or v[0].empty]
    if missing:
        print("Yahoo has no data for %d of %d symbols:" % (len(missing), len(got)), ", ".join(missing[:15]))
    return {k: v for k, v in got.items() if k not in missing}


def settled(close):
    """For each day: is the lowest close of the last year 10+ sessions old, and the price above its 20-day average?"""
    old_low = close.shift(10).rolling(240, min_periods=190).min() <= close.rolling(10).min()
    return old_low & (close > close.rolling(20).mean())


def nifty_falling(close):
    return (close < close.rolling(200).mean()) & (close < close.shift(63))


def observations(sym, close, divs, falling):
    c, dps = P.safe_series(close, divs)
    y = dps / c * 100
    calm, out = settled(close), []
    for t in c.groupby(c.index.to_period("M")).tail(1).index:
        end = t + P.YEAR
        if t < close.index[0] + 5 * P.YEAR or end > close.index[-1] or y[t] < cfg["prefilter"]["min_yield_pct"]:
            continue
        if P.years_paid(divs, t) < cfg["prefilter"]["min_years_paid"]:
            continue
        past = y[(y.index > t - 5 * P.YEAR) & (y.index <= t) & (y > 0)]
        if len(past) < 135:
            continue
        px1 = close[close.index <= end].iloc[-1]
        got = divs[(divs.index > t) & (divs.index <= end)].sum()
        low = close[(close.index > t - P.YEAR) & (close.index <= t)].min()
        out.append((sym, t.to_period("M"), y[t] / past.median(), (px1 + got) / c[t] * 100 - 100, got < 0.8 * dps[t],
                    (c[t] / low - 1) * 100, got / c[t] * 100, bool(calm[t]), bool(falling.asof(t)),
                    min(0.0, (close[(close.index > t) & (close.index <= t + P.YEAR / 2)].min() / c[t] - 1) * 100),
                    np.mean([(px1 + divs[(divs.index > d) & (divs.index <= end)].sum()) / close.asof(d) * 100 - 100
                             for d in (t, t + pd.Timedelta(days=30), t + pd.Timedelta(days=60))])))
    return out


def main():
    prices = yahoo(sorted(D.universe()))
    falling = nifty_falling(yahoo(["NIFTYBEES"])["NIFTYBEES"][0])
    rows = [o for s, (c, d) in prices.items() if len(d) >= 5 for o in observations(s, c, d, falling)]
    df = pd.DataFrame(rows, columns=["symbol", "month", "rel", "fwd", "cut", "above_low", "income",
                                     "settled", "falling", "drop", "parts"])
    df["cheap"] = df["rel"] >= 1
    print(f"{len(df)} stock-months, {df['symbol'].nunique()} stocks, {df['month'].min()} to {df['month'].max()}\n")
    m = df.pivot_table(index="month", columns="cheap", values="fwd", aggfunc="mean")
    n = df.pivot_table(index="month", columns="cheap", values="fwd", aggfunc="count")
    m = m[(n >= 5).all(axis=1)]
    edge = m[True] - m[False]
    by_year = pd.DataFrame({"cheap_12m_%": m[True], "dear_12m_%": m[False], "edge": edge}).groupby(m.index.year).mean()
    print(by_year.round(1).to_string())
    # 12-month windows overlap: the honest sample size is the number of separate years, not months
    ey = by_year["edge"]
    print(f"\nmean edge {edge.mean():+.1f} points a year; positive in {(ey > 0).sum()} of {len(ey)} start years; "
          f"t over years {ey.mean() / (ey.std(ddof=1) / math.sqrt(len(ey))):.1f}")
    print(f"dividend cut by 20%+ in the next year: cheap {df[df.cheap].cut.mean():.0%}, dear {df[~df.cheap].cut.mean():.0%}")
    b = pd.cut(df["rel"], [0, .8, 1, 1.2, 1.5, np.inf])
    print("\nby yield / own median:\n" + df.assign(ex=df["fwd"] - df.groupby("month")["fwd"].transform("mean"))
          .groupby(b, observed=True).agg(n=("fwd", "size"), vs_month_avg=("ex", "mean"), cut=("cut", "mean")).round(2).to_string())
    near_low(df)
    falling_knife(df[(df["above_low"] <= NEAR_LOW_PCT) & df["cheap"]])


def near_low(df):
    """Near the 52-week low against the other dividend payers of the same month, for all and for the CHEAP ones only."""
    df = df.assign(near=df["above_low"] <= NEAR_LOW_PCT)
    for name, g in (("all dividend payers", df), ("only those cheap on yield", df[df["cheap"]])):
        m = g.pivot_table(index="month", columns="near", values="fwd", aggfunc="mean")
        n = g.pivot_table(index="month", columns="near", values="fwd", aggfunc="count")
        edge = (m[True] - m[False])[(n >= 5).all(axis=1)]
        ey = edge.groupby(edge.index.year).mean()
        print(f"\nwithin {NEAR_LOW_PCT}% of the 52-week low, {name}: {edge.mean():+.1f} points a year against the rest; "
              f"better in {(ey > 0).sum()} of {len(ey)} start years; t over years {ey.mean() / (ey.std(ddof=1) / math.sqrt(len(ey))):.1f}")
        print("  by start year: " + ", ".join(f"{y} {v:+.0f}" for y, v in ey.items()))
        print(g.groupby("near").agg(n=("fwd", "size"), total_return=("fwd", "median"), income=("income", "median"),
                                    lost_money=("fwd", lambda v: (v < 0).mean()), cut=("cut", "mean")).round(2).to_string())



def falling_knife(g):
    """Only stocks cheap on yield AND near their 52-week low, the ones the ACCUMULATE list is made of."""
    print(f"\n=== cheap and near the low: {len(g)} stock-months, {g['month'].nunique()} months ===")
    show = lambda by: g.groupby(by).agg(n=("fwd", "size"), months=("month", "nunique"), total_return=("fwd", "median"),
                                        lost_money=("fwd", lambda v: (v < 0).mean()), drop=("drop", "median"),
                                        drop_over_20=("drop", lambda v: (v < -20).mean()), cut=("cut", "mean")).round(2).to_string()
    for by in ("settled", "falling", ["falling", "settled"]):
        print("\n" + show(by))
    for col in ("settled", "falling"):
        for what in ("drop", "fwd"):
            m = g.pivot_table(index="month", columns=col, values=what, aggfunc="mean") if col == "settled" else None
            if m is None:
                continue
            e = (m[True] - m[False]).dropna()
            ey = e.groupby(e.index.year).mean()
            print(f"{col}, same month, {what}: {ey.mean():+.1f} points; better in {(ey > 0).sum()} of {len(ey)} years; "
                  f"t over years {ey.mean() / (ey.std(ddof=1) / math.sqrt(len(ey))):.1f}")
    y = g.groupby([g["month"].dt.year, "falling"])[["fwd", "drop"]].mean().round(0).unstack()
    print("\nby start year and Nifty falling:\n" + y.to_string())
    print(f"\n3 monthly parts against all at once, return to the same end date: {g['parts'].mean():.1f}% against {g['fwd'].mean():.1f}% "
          f"(Nifty falling: {g[g.falling]['parts'].mean():.1f}% against {g[g.falling]['fwd'].mean():.1f}%)")


if __name__ == "__main__":
    main()
