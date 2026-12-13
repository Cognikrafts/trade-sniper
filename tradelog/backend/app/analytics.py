"""Combines journal trades with your reviews and computes dashboard stats."""
from collections import defaultdict
from datetime import date, timedelta

from sqlalchemy.orm import Session

from .models import JournalTrade, Strategy, TradeReview
from .timeutil import now_ist, time_bucket

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def trade_rows(db: Session, start: date | None = None, end: date | None = None,
               account: str | None = None) -> list[dict]:
    q = db.query(JournalTrade)
    if account:
        q = q.filter(JournalTrade.account == account)
    trades = q.all()
    reviews = {r.trade_key: r for r in db.query(TradeReview).all()}
    strategies = {s.id: s.name for s in db.query(Strategy).all()}
    rows = []
    for t in trades:
        ref = t.exit_time if t.status == "CLOSED" else (t.entry_time or t.exit_time)
        if ref and start and ref.date() < start:
            continue
        if ref and end and ref.date() > end:
            continue
        rows.append(to_row(t, reviews.get(t.key), strategies))
    rows.sort(key=lambda r: r["ref_time"] or "", reverse=True)
    return rows


def to_row(t: JournalTrade, rv: TradeReview | None, strategies: dict) -> dict:
    charges = (rv.charges if rv and rv.charges else 0.0)
    net = round(t.gross_pnl - charges, 2) if t.gross_pnl is not None and t.status == "CLOSED" else None
    r_mult = None
    if rv and rv.stop_loss and t.avg_entry and net is not None:
        risk = abs(t.avg_entry - rv.stop_loss) * t.qty
        r_mult = round(net / risk, 2) if risk else None
    end = t.exit_time if t.status == "CLOSED" else now_ist()
    holding = None
    if t.entry_time and end:
        holding = "INTRADAY" if t.entry_time.date() == end.date() else "POSITIONAL"
    ref = t.exit_time if t.status == "CLOSED" else (t.entry_time or t.exit_time)
    return {
        "key": t.key, "account": t.account or "live", "tradingsymbol": t.tradingsymbol, "exchange": t.exchange, "segment": t.segment,
        "product": t.product, "direction": t.direction, "status": t.status,
        "entry_time": t.entry_time.isoformat() if t.entry_time else None,
        "exit_time": t.exit_time.isoformat() if t.exit_time else None,
        "ref_time": ref.isoformat() if ref else None,
        "qty": t.qty, "open_qty": t.open_qty, "avg_entry": t.avg_entry, "avg_exit": t.avg_exit,
        "gross_pnl": t.gross_pnl, "charges": charges, "net_pnl": net, "r_multiple": r_mult,
        "holding": holding, "time_bucket": time_bucket(t.entry_time),
        "weekday": WEEKDAYS[t.entry_time.weekday()] if t.entry_time else None,
        "strategy_id": rv.strategy_id if rv else None,
        "strategy": strategies.get(rv.strategy_id) if rv and rv.strategy_id else None,
        "emotion": rv.emotion if rv else None,
        "followed_plan": rv.followed_plan if rv else None,
        "rules_checked": rv.rules_checked if rv else None,
        "rating": rv.rating if rv else None,
        "stop_loss": rv.stop_loss if rv else None, "target": rv.target if rv else None,
        "notes": rv.notes if rv else None, "screenshot": rv.screenshot if rv else None,
        "tags": [{"id": g.id, "name": g.name, "kind": g.kind} for g in (rv.tags if rv else [])],
        "reviewed": rv is not None,
    }


def _group(rows, keyfn):
    g = defaultdict(lambda: {"pnl": 0.0, "count": 0, "wins": 0})
    for r in rows:
        keys = keyfn(r)
        for k in (keys if isinstance(keys, list) else [keys]):
            k = k or "Untagged"
            g[k]["pnl"] += r["net_pnl"]
            g[k]["count"] += 1
            g[k]["wins"] += 1 if r["net_pnl"] > 0 else 0
    return [{"name": k, "pnl": round(v["pnl"], 2), "count": v["count"],
             "win_rate": round(100 * v["wins"] / v["count"], 1) if v["count"] else 0}
            for k, v in sorted(g.items(), key=lambda kv: kv[1]["pnl"])]


def _drawdown(closed: list[dict]) -> float:
    """Max drawdown of the cumulative net P&L, by exit day."""
    daily = defaultdict(float)
    for r in closed:
        daily[r["exit_time"][:10]] += r["net_pnl"]
    cum = peak = dd = 0.0
    for d in sorted(daily):
        cum += daily[d]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return round(dd, 2)


def _stats(closed: list[dict]) -> dict:
    pnls = [r["net_pnl"] for r in closed]
    wins = [p for p in pnls if p > 0]
    gross_win, gross_loss = sum(wins), abs(sum(p for p in pnls if p <= 0))
    rs = [r["r_multiple"] for r in closed if r["r_multiple"] is not None]
    planned = [r["followed_plan"] for r in closed if r["followed_plan"] is not None]
    n = len(closed)
    return {
        "trades": n,
        "net_pnl": round(sum(pnls), 2),
        "win_rate": round(100 * len(wins) / n, 1) if n else 0,
        "expectancy": round(sum(pnls) / n, 2) if n else 0,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
        "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
        "r_trades": len(rs),
        "max_drawdown": _drawdown(closed),
        "plan_followed_pct": round(100 * sum(planned) / len(planned), 1) if planned else None,
    }


def strategy_stats(closed: list[dict], recent_days: int = 30) -> dict:
    """Side-by-side stats per strategy, plus a cumulative P&L curve for each.

    `recent` covers the last `recent_days` before the latest exit in `closed`,
    so it stays meaningful for past date ranges as well as the current one.
    """
    groups = defaultdict(list)
    for r in closed:
        groups[r["strategy"] or "Untagged"].append(r)
    last = max((r["exit_time"][:10] for r in closed), default=None)
    cutoff = (date.fromisoformat(last) - timedelta(days=recent_days - 1)).isoformat() if last else None

    table = []
    for name, rs in groups.items():
        recent = [r for r in rs if r["exit_time"][:10] >= cutoff]
        row = {"name": name, **_stats(rs),
               "last_trade": max(r["exit_time"][:10] for r in rs),
               "recent": {k: v for k, v in _stats(recent).items()
                          if k in ("trades", "net_pnl", "win_rate", "expectancy")}}
        table.append(row)
    table.sort(key=lambda x: x["net_pnl"], reverse=True)

    # one row per exit day, one cumulative column per strategy (carried forward)
    daily = defaultdict(lambda: defaultdict(float))
    for r in closed:
        daily[r["exit_time"][:10]][r["strategy"] or "Untagged"] += r["net_pnl"]
    cum = {name: 0.0 for name in groups}
    curves = []
    for d in sorted(daily):
        for name, p in daily[d].items():
            cum[name] += p
        curves.append({"date": d, **{k: round(v, 2) for k, v in cum.items()}})
    return {"strategy_table": table, "strategy_curves": curves,
            "recent_days": recent_days, "recent_from": cutoff}


def summary(rows: list[dict]) -> dict:
    closed = sorted([r for r in rows if r["status"] == "CLOSED" and r["net_pnl"] is not None],
                    key=lambda r: r["exit_time"])
    pnls = [r["net_pnl"] for r in closed]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    total = round(sum(pnls), 2)
    gross_win, gross_loss = sum(wins), abs(sum(losses))

    equity, peak, max_dd, cum = [], 0.0, 0.0, 0.0
    daily = defaultdict(lambda: {"pnl": 0.0, "count": 0})
    for r in closed:
        d = r["exit_time"][:10]
        daily[d]["pnl"] += r["net_pnl"]
        daily[d]["count"] += 1
    for d in sorted(daily):
        cum += daily[d]["pnl"]
        peak = max(peak, cum)
        max_dd = min(max_dd, cum - peak)
        equity.append({"date": d, "equity": round(cum, 2), "pnl": round(daily[d]["pnl"], 2)})

    rs = [r["r_multiple"] for r in closed if r["r_multiple"] is not None]
    reviewed = sum(1 for r in rows if r["reviewed"])
    return {
        "kpis": {
            "net_pnl": total, "trades": len(closed), "wins": len(wins), "losses": len(losses),
            "win_rate": round(100 * len(wins) / len(closed), 1) if closed else 0,
            "avg_win": round(gross_win / len(wins), 2) if wins else 0,
            "avg_loss": round(-gross_loss / len(losses), 2) if losses else 0,
            "expectancy": round(total / len(closed), 2) if closed else 0,
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss else None,
            "max_drawdown": round(max_dd, 2),
            "best": max(pnls) if pnls else 0, "worst": min(pnls) if pnls else 0,
            "avg_r": round(sum(rs) / len(rs), 2) if rs else None,
            "charges": round(sum(r["charges"] for r in closed), 2),
            "open_trades": sum(1 for r in rows if r["status"] == "OPEN"),
            "unreviewed": len(rows) - reviewed,
        },
        "equity_curve": equity,
        "daily": [{"date": d, "pnl": round(v["pnl"], 2), "count": v["count"]} for d, v in sorted(daily.items())],
        **strategy_stats(closed),
        "by_strategy": _group(closed, lambda r: r["strategy"]),
        "by_mistake": _group(closed, lambda r: [t["name"] for t in r["tags"] if t["kind"] == "MISTAKE"] or "No mistake"),
        "by_emotion": _group(closed, lambda r: r["emotion"]),
        "by_time_bucket": _group(closed, lambda r: r["time_bucket"]),
        "by_weekday": _group(closed, lambda r: r["weekday"]),
        "by_segment": _group(closed, lambda r: r["segment"]),
        "by_holding": _group(closed, lambda r: r["holding"]),
        "by_symbol": _group(closed, lambda r: r["tradingsymbol"])[:5] + _group(closed, lambda r: r["tradingsymbol"])[-5:]
        if len({r["tradingsymbol"] for r in closed}) > 10 else _group(closed, lambda r: r["tradingsymbol"]),
    }
