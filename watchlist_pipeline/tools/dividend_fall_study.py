"""How do volume and delivery behave when a dividend stock falls, and which way of buying in parts worked best?

Data: Tapetide daily prices, volume and delivery since mid-2021 for NSE stocks with 5+ years of dividends today, saved by hand
in data/.pipeline/cache/volume/<SYMBOL>.json as [[date, close, volume, delivery %, low], ...].

Fixed before the first run:
  fall          close against the highest close of the last 250 sessions
  volume        average of the last 10 sessions / average of the 120 sessions before them. Under 0.7 = DRY, over 1.5 = HEAVY
  delivery      shares taken for delivery, same comparison
  observation   every 5th session, stock down 10%+; results: return after 6 and 12 months incl. dividends, worst drop in 6 months
  plans         money for 3 equal parts, set aside the day a stock is first 15% down. Result after 12 months on ALL the money,
                cash waiting earns 6% a year, dividends counted:
                  once        everything on day one
                  monthly     day one, +21 and +42 sessions
                  ladder      at 15%, 25% and 35% under the high
                  dry         day one's part waits for DRY volume, then each next part needs DRY volume and a price 5% lower
                  own ladder  at the median, 75th and 90th percentile of the stock's OWN earlier falls (2+ earlier falls known)

Added after the first run, as yardsticks only: volume when a stock is NOT down 10%, and "60% once" = 60% of the money on day one,
40% kept in cash, because the ladder leaves about 40% unused.
Then, for a stock found when it is ALREADY 25% down (parts 1 and 2 both reached): buy both at once, or keep 21 sessions between parts?

Known bias: today's dividend payers only, so stocks that stopped paying are missing and every plan looks better than it was.
5.5 years with one strong market: the number of separate falls, not of rows, is the real sample.

    cd data && python ../tools/dividend_fall_study.py
"""
import json
import math
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "steps"))
import dividend_data as D  # noqa: E402
import dividend_picks as P  # noqa: E402

FOLDER = Path(".pipeline") / "cache" / "volume"
STEPS = (15, 25, 35)
CASH = 0.06 / 250


class Saved:
    """Saved data only: this tool never spends API calls."""
    calls = 0

    def can(self, n=1):
        return False

    def get(self, *_, **__):
        return None


def load():
    div, out = D.Dividends(D.actions(Saved(), date.today()), date.today()), {}
    for f in sorted(FOLDER.glob("*.json")):
        d = pd.DataFrame(json.loads(f.read_text()), columns=["date", "close", "volume", "delivery", "low"])
        d.index = pd.DatetimeIndex(d.pop("date"))
        d = d.astype(float)
        d = d[~d.index.duplicated()]
        if len(d) < 500 or (d["close"].pct_change().abs() > 0.45).any():       # too short, or an unadjusted split
            continue
        out[f.stem] = features(d, div.series(f.stem))
    return out


def features(d, divs):
    d["fall"] = (1 - d["close"] / d["close"].rolling(250, min_periods=120).max()) * 100
    usual = lambda s: s.rolling(10).mean() / s.shift(10).rolling(120, min_periods=100).mean()
    d["vol"] = usual(d["volume"])
    d["dlv"] = usual(d["volume"] * d["delivery"] / 100)
    d["dlv_pct"] = d["delivery"].rolling(10).mean() - d["delivery"].shift(10).rolling(120, min_periods=100).mean()
    paid = divs.reindex(d.index.union(divs.index)).fillna(0).cumsum().reindex(d.index)
    d["paid"] = paid
    for name, n in (("r6", 125), ("r12", 250)):
        d[name] = ((d["close"].shift(-n) + paid.shift(-n) - paid) / d["close"] - 1) * 100
    d["drop"] = ((d["close"][::-1].rolling(125, min_periods=125).min()[::-1].shift(-1) / d["close"] - 1) * 100).clip(upper=0)
    return d


# ------------------------------------------------------------------ 1. what happens during a fall
def observations(data):
    rows = []
    for s, d in data.items():
        x = d.iloc[::5]
        x = x[(x["fall"] >= 10) & x["vol"].notna()].copy()
        x["symbol"] = s
        rows.append(x)
    o = pd.concat(rows)
    o["depth"] = pd.cut(o["fall"], [10, 15, 20, 25, 30, 40, 100], right=False, labels=["10-15", "15-20", "20-25", "25-30", "30-40", "40+"])
    o["volume_is"] = pd.cut(o["vol"], [0, 0.7, 1.5, np.inf], labels=["DRY", "normal", "HEAVY"])
    o["quarter"] = o.index.to_period("Q")
    return o


def summary(g):
    return pd.Series({"n": len(g), "stocks": g["symbol"].nunique(), "r6": g["r6"].median(), "r12": g["r12"].median(),
                      "lost_12m": (g["r12"].dropna() < 0).mean() * 100, "more_drop": g["drop"].median(),
                      "drop_over_20": (g["drop"].dropna() < -20).mean() * 100})


def fair_gap(o, col, a, b, what):
    """a minus b inside the same quarter and depth, so a market rebound does not decide it; t over quarters."""
    m = o.dropna(subset=[what]).groupby(["quarter", "depth", col], observed=True)[what].agg(["mean", "size"]).unstack(col)
    ok = (m["size"][a] >= 5) & (m["size"][b] >= 5)
    q = (m["mean"][a] - m["mean"][b])[ok].groupby("quarter").mean()
    t = q.mean() / (q.std(ddof=1) / math.sqrt(len(q))) if len(q) > 2 else math.nan
    return f"{q.mean():+.1f} (better in {(q > 0).sum()} of {len(q)} quarters, t {t:.1f})"


def study_falls(data):
    o = observations(data)
    print(f"{len(data)} stocks, {o.index.min():%b %Y} to {o.index.max():%b %Y}, {len(o)} weekly readings of a stock 10%+ down\n")
    print("1a. Volume by depth of the fall (1.0 = usual)")
    print(o.groupby("depth", observed=True).agg(n=("vol", "size"), volume=("vol", "median"), delivered=("dlv", "median"),
          delivery_pct_change=("dlv_pct", "median"), dry=("vol", lambda v: (v < 0.7).mean() * 100),
          heavy=("vol", lambda v: (v > 1.5).mean() * 100)).round(2).to_string())
    calm = pd.concat([d.loc[d["fall"] < 10, ["vol", "dlv"]].iloc[::5] for d in data.values()]).dropna()
    print(f"yardstick, under 10% down: volume {calm['vol'].median():.2f}, delivered {calm['dlv'].median():.2f}, "
          f"dry {(calm['vol'] < 0.7).mean():.0%}, heavy {(calm['vol'] > 1.5).mean():.0%}")
    print("\n1b. Volume by what the price did in the last 10 sessions (stocks 10%+ down)")
    move = pd.concat([d["close"].pct_change(10).mul(100).rename("m").iloc[::5].to_frame().assign(symbol=s) for s, d in data.items()])
    o2 = o.set_index("symbol", append=True).join(move.set_index("symbol", append=True)["m"])
    o2["last_10"] = pd.cut(o2["m"], [-100, -15, -8, -3, 3, 100], labels=["fell 15%+", "fell 8-15%", "fell 3-8%", "flat", "rose"])
    print(o2.groupby("last_10", observed=True).agg(n=("vol", "size"), volume=("vol", "median"), delivered=("dlv", "median"),
          dry=("vol", lambda v: (v < 0.7).mean() * 100), heavy=("vol", lambda v: (v > 1.5).mean() * 100)).round(2).to_string())
    print("\n1c. What came next, by depth and volume (medians, %)")
    print(o.groupby(["depth", "volume_is"], observed=True)[["symbol", "r6", "r12", "drop"]].apply(summary).round(1).to_string())
    print("\n1d. Same quarter, same depth: DRY minus HEAVY")
    for w, name in (("r6", "6-month return"), ("r12", "12-month return"), ("drop", "further drop")):
        print(f"  {name}: {fair_gap(o, 'volume_is', 'DRY', 'HEAVY', w)};  against normal: {fair_gap(o, 'volume_is', 'DRY', 'normal', w)}")
    o["delivery_is"] = np.where(o["dlv_pct"] > 5, "UP", np.where(o["dlv_pct"] < -5, "DOWN", "same"))
    print("  delivery share 5+ points UP minus DOWN, 12-month return:", fair_gap(o, "delivery_is", "UP", "DOWN", "r12"))


# ------------------------------------------------------------------ 2. ways of buying
def falls(close):
    """[(peak day, deepest fall %, its day, day it was made good or None)] for falls of 10%+ from a running high."""
    out, peak, at = [], close.iloc[0], close.index[0]
    worst, day = 0.0, None
    for t, c in close.items():
        if c >= peak:
            if worst >= 10:
                out.append((at, worst, day, t))
            peak, at, worst, day = c, t, 0.0, None
        elif (1 - c / peak) * 100 > worst:
            worst, day = (1 - c / peak) * 100, t
    if worst >= 10:
        out.append((at, worst, day, None))
    return out


def result(d, i, buys):
    """% after 250 sessions on all the money. buys = [session offsets], one per part; None = never bought."""
    end, total = i + 250, 0.0
    px, paid = d["close"].to_numpy(), d["paid"].to_numpy()
    for b in buys:
        if b is None:
            total += (1 + CASH) ** 250
        else:
            total += (1 + CASH) ** (b - i) * (px[end] + paid[end] - paid[b]) / px[b]
    return (total / len(buys) - 1) * 100


def first(cond, start, end):
    hit = np.flatnonzero(cond[start:end])
    return start + int(hit[0]) if len(hit) else None


def study_plans(data):
    rows = []
    for s, d in data.items():
        fall, vol, px = d["fall"].to_numpy(), d["vol"].to_numpy(), d["close"].to_numpy()
        past, i = falls(d["close"]), 370
        while i < len(d) - 250:
            if not (fall[i] >= 15 and fall[i - 1] < 15 and not math.isnan(vol[i])):
                i += 1
                continue
            end, high = i + 250, px[i] / (1 - fall[i] / 100)
            ladder = [i] + [first(px <= high * (1 - x / 100), i, end) for x in STEPS[1:]]
            dry, at, limit = [], i, math.inf
            for _ in range(3):
                b = first((vol < 0.7) & (px <= limit), at, end) if at is not None else None
                dry.append(b)
                at, limit = (b + 1, px[b] * 0.95) if b is not None else (None, limit)
            known = [w for _, w, _, healed in past if healed is not None and healed < d.index[i]]
            own = [first(px <= high * (1 - q / 100), i, end) for q in np.percentile(known, [50, 75, 90])] if len(known) >= 2 else None
            plans = {"once": [i] * 3, "monthly": [i, i + 21, i + 42], "ladder": ladder, "dry": dry}
            r = {"symbol": s, "day": d.index[i], "own_known": own is not None}
            for name, b in {**plans, **({"own ladder": own} if own else {})}.items():
                r[name], r[name + "_in"] = result(d, i, b), sum(x is not None for x in b) / 3
                r[name + "_worst"] = min(np.mean([px[t] / px[x] if x is not None and x <= t else 1 for x in b]) for t in range(i, end, 5)) * 100 - 100
            r["60% once"], r["60% once_in"] = 0.6 * r["once"] + 0.4 * ((1 + CASH) ** 250 - 1) * 100, 0.6
            r["60% once_worst"] = 0.6 * r["once_worst"]
            rows.append(r)
            i = end                                                     # one plan at a time per stock: no overlap
    r = pd.DataFrame(rows)
    names = ["once", "monthly", "ladder", "dry", "60% once", "own ladder"]
    r["quarter"] = r["day"].dt.to_period("Q")

    def show(g, cols):
        return pd.DataFrame({n: {"falls": g[n].notna().sum(), "median %": g[n].median(), "average %": g[n].mean(),
                                 "lost money %": (g[n].dropna() < 0).mean() * 100, "worst tenth %": g[n].quantile(.1),
                                 "money used %": g[n + "_in"].mean() * 100, "deepest loss on the way %": g[n + "_worst"].median()}
                             for n in cols}).T.round(1).to_string()
    print(f"\n2. Buying plans: {len(r)} falls of 15%+ in {r['symbol'].nunique()} stocks, {r['day'].min():%b %Y} to {r['day'].max():%b %Y}")
    print(show(r, names[:5]))
    k = r[r["own_known"]]
    print(f"\n   only the {len(k)} falls where the stock's own earlier falls were known")
    print(show(k, names))
    print("\n   against buying once, by quarter the fall began (average points)")
    r["ladder - 60%"] = r["ladder"] - r["60% once"] + r["once"]
    for n in names[1:] + ["ladder - 60%"]:
        q = (r[n] - r["once"]).groupby(r["quarter"]).agg(["mean", "size"])
        q = q[q["size"] >= 5]["mean"]
        print(f"   {n:12} {q.mean():+.1f}, better in {(q > 0).sum()} of {len(q)} quarters, t {q.mean() / (q.std(ddof=1) / math.sqrt(len(q))):.1f}")


def study_late_start(data):
    rows = []
    for s, d in data.items():
        fall, px, i = d["fall"].to_numpy(), d["close"].to_numpy(), 370
        while i < len(d) - 250:
            if not (fall[i] >= 25 and fall[i - 1] < 25):
                i += 1
                continue
            end, high = i + 250, px[i] / (1 - fall[i] / 100)
            paced = [i]
            for x in STEPS[1:]:
                paced.append(first(px <= high * (1 - x / 100), paced[-1] + 21, end) if paced[-1] is not None else None)
            plans = {"once": [i] * 3, "both at once": [i, i, first(px <= high * 0.65, i, end)], "month apart": paced}
            r = {"day": d.index[i]}
            for n, b in plans.items():
                r[n], r[n + "_in"] = result(d, i, b), sum(x is not None for x in b) / 3
            rows.append(r)
            i = end
    r = pd.DataFrame(rows)
    print(f"\n4. Found when already 25% down: {len(r)} falls")
    print(pd.DataFrame({n: {"median %": r[n].median(), "average %": r[n].mean(), "lost money %": (r[n] < 0).mean() * 100,
                            "worst tenth %": r[n].quantile(.1), "money used %": r[n + "_in"].mean() * 100}
                        for n in ("once", "both at once", "month apart")}).T.round(1).to_string())


def main():
    data = load()
    study_falls(data)
    study_plans(data)
    study_late_start(data)
    deep = [w for d in data.values() for _, w, _, _ in falls(d["close"])]
    print("\n3. How deep falls of 10%+ went, all stocks:", {q: round(float(np.percentile(deep, q)), 1) for q in (25, 50, 75, 90)}, "falls:", len(deep))


if __name__ == "__main__":
    main()
