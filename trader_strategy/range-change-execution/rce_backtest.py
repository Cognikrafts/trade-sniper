"""Backtest of the Range, Change, Execution rules on saved one-minute candles.

    ..\\nse-intraday\\.venv\\Scripts\\python.exe rce_backtest.py

Development months only (December 2023 to May 2026). There is no option for the held-back
months. Settings were fixed before the first run: changing them after seeing a result makes
the pass mark meaningless. Reads ../nse-intraday; writes only data/trades.csv here.
"""
import csv
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from statistics import mean, stdev
from types import SimpleNamespace

from rules import find, load, settings               # also puts ../nse-intraday on the path
from engine import hhmm, net_pnl, size

SET = SimpleNamespace(
    swing_15m=2, swing_1m=3,                         # candles each side of a swing
    impulse=1.5,                                     # gap candle range vs the last 20
    stop_buffer=0.05,                                # beyond the trend line, share of the distance
    min_stop_pct=0.3,                                # % of price, buffer included
    min_rr=4,
    order_minutes=30,                                # then an unfilled order is cancelled
    first_setup=560, last_setup=870,                 # 09:20 up to 14:30
    tick=0.05,
    min_trades=100)
LAST_DEVELOPMENT_MONTH = "2026-05"
FIELDS = ["date", "symbol", "side", "signal", "in", "out", "qty", "entry", "stop", "target", "exit",
          "reason", "charges", "pnl", "r", "gross_r"]


# -- one setup ---------------------------------------------------------------- #
def plan(r, s=SET):
    """(order, None) for a tradeable setup, else (None, why not)."""
    d = r["d"]
    if not r["fvg"]:
        return None, "no gap"
    if r["t15"] != d:
        return None, "against the 15-minute trend"
    if not r["stop_line"] or not r["broke_line"]:
        return None, "no usable trend line"
    ticks = r["entry"] / s.tick                      # the tick nearest the market: fills first
    entry = round((int(ticks + 1 - 1e-6) if d > 0 else int(ticks + 1e-6)) * s.tick, 2)
    dist = (entry - r["stop_line"]) * d * (1 + s.stop_buffer)
    if dist < entry * s.min_stop_pct / 100:
        return None, "stop too close"
    far = [t for t in r["targets"] if (t - entry) * d >= s.min_rr * dist]
    if not far:
        return None, "no 15-minute gap at 4R or more"
    return SimpleNamespace(d=d, m=r["m"], entry=entry, stop=entry - d * dist,
                           target=min(far, key=lambda t: abs(t - entry))), None


def follow(o, candles, bos, flat, slip, s=SET):
    """What happens to one order: (filled minute or None, end minute, price, exit, reason).

    bos = minutes of a one-minute BOS in the trade's direction. Prices are mirrored for
    shorts, so up is always profit. If a candle touches both stop and target, the stop counts.
    """
    d, entry, stop, target = o.d, o.entry * o.d, o.stop * o.d, o.target * o.d
    filled = price = None
    note, last = "stop", None
    out = lambda p: (p - abs(p) * slip / 100) * d    # stops and timed exits slip
    for c in candles:
        if c.m <= o.m:
            continue
        op, hi, lo = (c.o, c.h, c.l) if d > 0 else (-c.o, -c.l, -c.h)
        if filled is None:
            if c.m > o.m + s.order_minutes or c.m >= flat:
                return None, c.m, None, None, "order expired"
            if lo < entry:                           # must trade THROUGH the limit
                filled, price = c.m, min(op, entry)
                if lo <= stop:
                    return filled, c.m, price * d, out(min(price, stop)), note
            elif hi >= target:
                return None, c.m, None, None, "target reached before entry"
            last = c
            continue
        last = c
        if c.m >= flat:
            return filled, c.m, price * d, out(op), "end of day"
        if lo <= stop:
            return filled, c.m, price * d, out(min(op, stop)), note
        if hi > target:
            return filled, c.m, price * d, target * d, "target"
        if c.m in bos and stop < price:              # applies from the next minute
            stop, note = price, "breakeven"
    if filled is None:
        return None, (last.m if last else o.m), None, None, "order expired"
    return filled, last.m, price * d, out(last.c * d), "data ended"


def job(a):
    """Every order one stock produces in one month, with its outcome taken on its own."""
    sym, rank, month = a
    cfg = settings.load()
    days = load(cfg, sym, month)
    if not days:
        return None
    bos, stats, orders = set(), Counter(), []
    rows = find(days, SET.swing_15m, SET.swing_1m, SET.impulse, bos)
    today = dict(days)
    for r in rows:
        if r["date"][:7] != month or not SET.first_setup <= r["m"] < SET.last_setup:
            continue
        stats["1. ChoCH"] += 1
        o, why = plan(r)
        if why:
            stats["skipped: " + why] += 1
            continue
        stats["2. orders possible"] += 1
        o.date, o.sym, o.rank = r["date"], sym, rank
        o.qty = size(o.d, o.entry, o.stop, cfg.risk, cfg.costs)
        o.result = follow(o, today[o.date], {m for x, m, d in bos if x == o.date and d == o.d},
                          cfg.session.flat_time, cfg.costs.slippage_pct)
        orders.append(o)
    return orders, stats


# -- the account --------------------------------------------------------------- #
def trade_all(orders, cfg, stats):
    """One order or position at a time, first come first served, within the daily limits."""
    trades, by_day = [], defaultdict(list)
    for o in orders:
        by_day[o.date].append(o)
    for day in sorted(by_day):
        free, count, pnl_today = 0, 0, 0.0
        for o in sorted(by_day[day], key=lambda o: (o.m, o.rank)):
            if (count >= cfg.risk.max_trades_per_day
                    or -pnl_today + cfg.risk.risk_per_trade > cfg.risk.max_daily_loss):
                stats["skipped: daily limit"] += 1
                continue
            if o.m < free:
                stats["skipped: already busy"] += 1
                continue
            if o.qty < 1:
                stats["skipped: stop too wide"] += 1
                continue
            filled, end, entry, exit_, reason = o.result
            free = end
            stats["3. orders placed"] += 1
            if filled is None:
                stats["not filled: " + reason] += 1
                continue
            count += 1
            pnl, fees = net_pnl(o.d, o.qty, entry, exit_, cfg.costs)
            pnl_today += pnl
            planned = abs(o.entry - o.stop) * o.qty
            trades.append({
                "date": day, "symbol": o.sym, "side": "LONG" if o.d > 0 else "SHORT",
                "signal": hhmm(o.m), "in": hhmm(filled), "out": hhmm(end), "qty": o.qty,
                "entry": round(entry, 2), "stop": round(o.stop, 2), "target": round(o.target, 2),
                "exit": round(exit_, 2), "reason": reason, "charges": round(fees, 2),
                "pnl": round(pnl, 2), "r": round(pnl / planned, 3),
                "gross_r": round((pnl + fees) / planned, 3)})
    return trades


def summarise(name, trades):
    net = sum(t["pnl"] for t in trades)
    print(f"\n{name}: {len(trades)} trades, Rs {net:+,.0f} after Rs "
          f"{sum(t['charges'] for t in trades):,.0f} charges")
    if len(trades) > 1:
        rs = [t["r"] for t in trades]
        wins, losses = sum(t["pnl"] for t in trades if t["pnl"] > 0), -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
        print(f"  Average {mean(rs):+.2f}R (+/- {1.96 * stdev(rs) / len(rs) ** .5:.2f})"
              f" | before charges {mean(t['gross_r'] for t in trades):+.2f}R"
              f" | winners {sum(r > 0 for r in rs) / len(rs):.0%}"
              f" | profit factor {wins / losses if losses else float('inf'):.2f}")
        print("  Exits:", ", ".join(f"{k} {v}" for k, v in Counter(t["reason"] for t in trades).most_common()))
    return net


def development_months(cfg, picks):
    months = sorted(picks)[:-cfg.validation.holdout_months]
    if not months or months[-1] > LAST_DEVELOPMENT_MONTH:
        raise SystemExit("The held-back months would be used. Check end_month and the shortlist.")
    return months


def main():
    cfg = settings.load()
    picks = settings.read_shortlist(cfg)
    months = development_months(cfg, picks)
    jobs = [(s, i, m) for m in months for i, s in enumerate(picks[m])]
    orders, stats, missing = [], Counter(), []
    with ProcessPoolExecutor(8) as ex:
        for a, x in zip(jobs, ex.map(job, jobs, chunksize=5)):
            if x is None:
                missing.append(f"{a[0]} {a[2]}")
                continue
            orders += x[0]
            stats += x[1]
    trades = trade_all(orders, cfg, stats)
    out = Path(__file__).resolve().parent / "data"
    out.mkdir(exist_ok=True)
    with open(out / "trades.csv", "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(trades)

    half = len(months) // 2
    print(f"{months[0]} to {months[-1]}, {len(jobs) - len(missing)} of {len(jobs)} stock-months")
    nets = [summarise("ALL", trades)]
    for part in (months[:half], months[half:]):
        nets.append(summarise(f"{part[0]} to {part[-1]}", [t for t in trades if t["date"][:7] in part]))
    fees = len(months) * (cfg.costs.subscription_per_month + cfg.costs.vm_per_month)
    print(f"\nKite and VM costs for the period, not included above: Rs {fees:,.0f}")
    print("\nSetups:")
    for k in sorted(stats):
        print(f"  {k}: {stats[k]:,}")
    if missing:
        print(f"\nNo data: {', '.join(missing[:8])}{' ...' if len(missing) > 8 else ''}")
    ok = len(trades) >= SET.min_trades and min(nets) > 0
    print(f"\n{'PASS' if ok else 'FAIL'}: needs {SET.min_trades}+ trades and a profit after charges"
          " overall and in both halves.")


if __name__ == "__main__":
    main()
