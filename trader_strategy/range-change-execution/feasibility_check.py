"""Can the video's rules be written as code, and how often do they fire?

    ..\\nse-intraday\\.venv\\Scripts\\python.exe feasibility_check.py      (about a minute)

Counts setups and measures stop size and cost. It deliberately does NOT compute profit or
loss, and never opens the held-back months (2026-06 to 2026-11). Reads the candles, shortlist
and cost settings of ../nse-intraday and writes nothing.
"""
from concurrent.futures import ProcessPoolExecutor
from statistics import median, quantiles

from rules import find, load, settings               # also puts ../nse-intraday on the path
from engine import charges, size

MONTHS = ["2024-02", "2024-07", "2024-12", "2025-05", "2025-10", "2026-03"]

VARIANTS = {"k1=2": (2, 2, 1.5), "k1=3": (2, 3, 1.5), "k1=5": (2, 5, 1.5), "k1=8": (2, 8, 1.5),
            "k15=3": (3, 3, 1.5), "no size filter": (2, 3, 0), "strict size 2.5x": (2, 3, 2.5)}


def job(a):
    sym, month = a
    cfg = settings.load()
    days = load(cfg, sym, month)
    if not days: return None
    res = {}
    for name, (k15, k1, imp) in VARIANTS.items():
        rows = [r for r in find(days, k15, k1, imp) if r["date"][:7] == month and 560 <= r["m"] < 870]
        for r in rows:
            r["sym"] = sym
            for s in ("line", "swing"):
                if r["fvg"] and r["stop_" + s]:
                    r["cost_" + s], r["pct_" + s] = cost(r, r["stop_" + s], cfg)
            if r["fvg"]:
                r["gap_pct"] = abs(r["entry"] - r["stop_gap"]) / r["entry"] * 100
        res[name] = rows
    # no look-ahead: cutting the data short must not change any earlier setup
    base = [(r["date"], r["m"], r["d"], r.get("entry"), r.get("line")) for r in find(days)]
    cut = days[:-3] + [(days[-3][0], days[-3][1][:200])]
    part = [(r["date"], r["m"], r["d"], r.get("entry"), r.get("line")) for r in find(cut)]
    ok = base[:len(part)] == part
    return sum(d[:7] == month for d, _ in days), res, ok


def cost(r, stop, cfg):
    e, d = r["entry"], r["d"]
    dist = abs(e - stop)
    stop = stop - d * 0.05 * dist                    # "slightly outside" the line
    q = size(d, e, stop, cfg.risk, cfg.costs)
    pct = abs(e - stop) / e * 100
    if q < 1: return None, pct
    fees = charges(e * q, stop * q, cfg.costs) + stop * q * cfg.costs.slippage_pct / 100
    return fees / (abs(e - stop) * q), pct


def aligned(rows, mode):
    if mode == "none": return rows
    return [r for r in rows if r["t15"] == r["d"] and (mode == "trend" or r["conf"])]


def q(xs):
    a = quantiles(xs, n=4); return f"{a[0]:.2f} / {a[1]:.2f} / {a[2]:.2f}"


if __name__ == "__main__":
    cfg = settings.load()
    picks = settings.read_shortlist(cfg)
    held = sorted(picks)[-cfg.validation.holdout_months:]
    assert not set(MONTHS) & set(held), held
    jobs = [(s, m) for m in MONTHS for s in picks[m]]
    with ProcessPoolExecutor(8) as ex:
        done = [x for x in ex.map(job, jobs, chunksize=4) if x]
    sd = sum(x[0] for x in done)
    print(f"stock-months {len(done)}/{len(jobs)}, stock-days {sd}, look-ahead check ok: "
          f"{sum(x[2] for x in done)}/{len(done)}")
    allr = {v: [r for x in done for r in x[1][v]] for v in VARIANTS}
    for v, rows in allr.items():
        f = [r for r in rows if r["fvg"]]
        t, c = aligned(f, "trend"), aligned(f, "confirmed")
        l = [r for r in t if r["stop_line"]]
        print(f"{v:<18} ChoCH/stock-day {len(rows)/sd:.2f} | +FVG {len(f)/sd:.2f} | +15m trend {len(t)/sd:.2f}"
              f" | 15m confirmed {len(c)/sd:.2f} | trend+line stop {len(l)/sd:.2f}")
    b = aligned([r for r in allr["k1=3"] if r["fvg"]], "trend")
    print("\nBASE k1=3, 15m trend, with FVG:", len(b))
    print("  line exists", sum(r["line"] is not None for r in b), "| usable as stop", sum(bool(r["stop_line"]) for r in b),
          "| swing stop usable", sum(bool(r["stop_swing"]) for r in b), "| 15m gap target exists", sum(bool(r["targets"]) for r in b))
    print("  gap-edge stop, % of price, quartiles", q([r["gap_pct"] for r in b]))
    n_days = len({r["date"] for r in b})
    for s in ("line", "swing"):
        u = [r for r in b if r.get("cost_" + s)]
        print(f"  {s} stop: % of price {q([r['pct_' + s] for r in u])} | cost in R {q([r['cost_' + s] for r in u])}")
        for floor in (0, 0.2, 0.3, 0.4, 0.5):
            w = [r for r in u if r["pct_" + s] >= floor]
            far = [r for r in w if any(abs(t - r["entry"]) >= 4 * r["entry"] * r["pct_" + s] / 100
                                       for t in r["targets"])]
            print(f"    stop >= {floor}%: {len(w)} setups, median cost {median(r['cost_' + s] for r in w):.2f}R,"
                  f" with a 15m gap target at 4R or more: {len(far)} = {len(far) / n_days:.1f} a day, all stocks")
    key = lambda r: (r["sym"], r["date"], r["d"], r["m"] // 5)
    A = {key(r) for r in b}
    for v in ("k1=2", "k1=5", "k1=8", "k15=3"):
        B = {key(r) for r in aligned([r for r in allr[v] if r["fvg"]], "trend")}
        print(f"  setups shared with {v}: {len(A & B) / len(A | B):.0%}")
    print("  against the 15m trend:", sum(r["t15"] == -r["d"] for r in allr["k1=3"] if r["fvg"]), "of",
          sum(r["fvg"] for r in allr["k1=3"]))
