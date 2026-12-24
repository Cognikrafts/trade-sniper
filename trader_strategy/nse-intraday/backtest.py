"""Step 3: simulate the strategy on the downloaded candles.

    python backtest.py            development months only; run as often as you like
    python backtest.py --final    adds the held-back months. ONE USE, after rules are fixed.
"""
import argparse
import csv
import json
from collections import Counter
from statistics import mean, stdev

import cloud
import settings
from engine import TRADE_FIELDS, DayEngine, Position, charges, net_pnl, size  # noqa: F401
from strategy import Candle, make_context


# -- one day ----------------------------------------------------------------- #
def run_day(day, stocks, cfg, stats):
    """stocks = [(symbol, context, today's candles)], most liquid first."""
    engine = DayEngine(day, [(sym, ctx) for sym, ctx, _ in stocks], cfg, stats)
    by_minute = {}
    for sym, _, candles in stocks:
        for c in candles:
            by_minute.setdefault(c.m, {})[sym] = c
    for m in sorted(by_minute):
        candles = by_minute[m]
        if engine.pending and engine.pending[0] in candles:
            engine.fill(m, candles[engine.pending[0]].o)
        engine.close_minute(m, candles)
        if m >= cfg.session.entry_end and engine.pos is None:
            break
    if engine.pos:
        pos = engine.pos
        engine.record(pos.close_at_last(), pos.last.m if pos.last else pos.minute)
    return engine.trades


# -- all months ------------------------------------------------------------- #
def sessions(rows, complete=True):
    """{date: [candles]} from (ts, o, h, l, c, v) rows. Part-day sessions are dropped."""
    days = {}
    for ts, o, h, l, c, v in rows:
        m = settings.minutes(ts[11:16])
        if 555 <= m < 930:                                    # 09:15 to 15:30
            days.setdefault(ts[:10], []).append(
                Candle(m, float(o), float(h), float(l), float(c), float(v)))
    return {d: x for d, x in days.items() if not complete or (len(x) >= 300 and x[0].m == 555)}


def load_month(cfg, symbol, month):
    """One month's sessions, or None if never downloaded."""
    path = settings.candle_file(cfg, symbol, month)
    if not path.exists():
        return None
    with open(path, newline="") as f:
        rows = csv.reader(f)
        next(rows, None)
        return sessions(rows)


def run(cfg, shortlist, months):
    trades, stats, gaps = [], Counter(), []
    for month in months:
        loaded = {}
        for sym in shortlist[month]:
            before = load_month(cfg, sym, settings.shift_month(month, -1))
            now = load_month(cfg, sym, month)
            if not before or not now:
                gaps.append(f"{sym} {month}")
            else:
                loaded[sym] = {**before, **now}
        market = sorted({d for days in loaded.values() for d in days})
        for i, day in enumerate(market):
            if day[:7] != month:
                continue
            prior = market[max(0, i - cfg.strategy.history_days):i]
            stocks = []
            for sym, days in loaded.items():
                if day not in days or any(d not in days for d in prior):
                    continue
                stats["stock-days checked"] += 1
                ctx = make_context([days[d] for d in prior], cfg.strategy)
                if ctx:
                    stats["stock-days with a direction"] += 1
                    stocks.append((sym, ctx, days[day]))
            if stocks:
                trades += run_day(day, stocks, cfg, stats)
    return trades, stats, gaps


# -- report ----------------------------------------------------------------- #
def summarise(name, trades, n_months, cfg):
    """Print one period's results and return its net profit after every cost."""
    fees = n_months * (cfg.costs.subscription_per_month + cfg.costs.vm_per_month)
    net = sum(t["pnl"] for t in trades) - fees
    print(f"\n{name}: {n_months} months, {len(trades)} trades")
    if trades:
        wins = [t["pnl"] for t in trades if t["pnl"] > 0]
        losses = -sum(t["pnl"] for t in trades if t["pnl"] <= 0)
        equity = peak = drawdown = streak = worst = 0
        for t in trades:
            equity += t["pnl"]
            peak = max(peak, equity)
            drawdown = max(drawdown, peak - equity)
            streak = streak + 1 if t["pnl"] <= 0 else 0
            worst = max(worst, streak)
        rs = [t["r"] for t in trades]
        error = f" (+/- {1.96 * stdev(rs) / len(rs) ** 0.5:.2f})" if len(rs) > 1 else ""
        print(f"  Win rate {len(wins) / len(trades):.0%} | average {mean(rs):+.2f}R{error}"
              f" | profit factor {sum(wins) / losses if losses else float('inf'):.2f}")
        print(f"  Trades Rs {sum(t['pnl'] for t in trades):+,.0f} after "
              f"Rs {sum(t['charges'] for t in trades):,.0f} charges"
              f" | max drawdown Rs {drawdown:,.0f} | longest losing run {worst}")
    print(f"  Net after Rs {fees:,.0f} Kite and VM costs: Rs {net:+,.0f} "
          f"({net / cfg.risk.capital / n_months:+.1%} of capital per month)")
    return net


def main(argv=None, cfg=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--final", action="store_true", help="use the held-back months (once)")
    args = ap.parse_args(argv)
    cfg = cfg or settings.load()
    shortlist = settings.read_shortlist(cfg)
    months = sorted(shortlist)
    n = cfg.validation.holdout_months
    if len(months) <= n:
        raise SystemExit(f"Need more than {n} shortlisted months; found {len(months)}.")
    develop, held = months[:-n], months[-n:]
    marker = cfg.data.data_dir / "holdout_used.json"
    if args.final and not marker.exists():
        cloud.download("backtest/holdout_used.json", marker)
    if args.final and marker.exists():
        used = json.loads(marker.read_text())
        if set(used["months"]) & set(held):
            raise SystemExit("These held-back months were already used, so they are no longer a "
                             "fair test. Paper trading is the next honest check.")

    trades, stats, gaps = run(cfg, shortlist, months if args.final else develop)
    if not stats["stock-days checked"]:
        raise SystemExit("No usable candles. Run: python kite_data.py")
    if args.final and gaps and {g.split()[-1] for g in gaps} & set(held):
        print("WARNING: some held-back stock-months have no data (listed below).")
    path = cfg.data.data_dir / "trades.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, TRADE_FIELDS)
        w.writeheader()
        w.writerows(trades)

    summarise("DEVELOPMENT", [t for t in trades if t["date"][:7] in develop], len(develop), cfg)
    passed = None
    if args.final:
        net = summarise("HELD BACK", [t for t in trades if t["date"][:7] in held], len(held), cfg)
        passed = len(trades) >= cfg.validation.min_trades and net > 0
        marker.write_text(json.dumps({"months": held, "net": round(net), "passed": passed}))
        cloud.upload(marker, "backtest/holdout_used.json")
        print(f"\n{'PASS' if passed else 'FAIL'}: needs {cfg.validation.min_trades}+ trades "
              f"(got {len(trades)}) and a held-back profit after all costs (Rs {net:+,.0f}).")
    print("\nSignal funnel:")
    for k, v in stats.items():
        print(f"  {k}: {v:,}")
    if gaps:
        print(f"\nWARNING: {len(gaps)} stock-months had no data and were left out, which can "
              f"flatter results: {', '.join(gaps[:8])}{' ...' if len(gaps) > 8 else ''}")
    print(f"\nTrades saved to {path}")
    return passed


if __name__ == "__main__":
    main()
