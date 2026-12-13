"""Daily and weekly trade summaries as Telegram-ready HTML text."""
from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy.orm import Session

from . import kite_service
from .analytics import strategy_stats, summary, trade_rows
from .timeutil import now_ist


def inr(v: float | None) -> str:
    if v is None:
        return "–"
    sign = "-" if v < 0 else ("+" if v > 0 else "")
    return f"{sign}₹{abs(v):,.0f}"


def _closed(rows: list[dict]) -> list[dict]:
    return [r for r in rows if r["status"] == "CLOSED" and r["net_pnl"] is not None]


def _kite_line(db: Session) -> str:
    s = kite_service.current_session(db)
    return "Kite: connected ✅" if s else "Kite: <b>not connected</b> ⚠️ data may be missing. Send /login"


def daily_report(db: Session, day: date | None = None) -> str:
    day = day or now_ist().date()
    rows = trade_rows(db, day, day, "live")
    closed = _closed(rows)
    k = summary(rows)["kpis"]
    lines = [f"📒 <b>Daily report (your real trades) · {day:%a %d %b %Y}</b>", _kite_line(db), ""]
    if not closed:
        lines.append("No closed trades today.")
    else:
        lines += [
            f"Net P&amp;L: <b>{inr(k['net_pnl'])}</b>  (charges {inr(k['charges'])})",
            f"Trades: {k['trades']}  ·  {k['wins']}W / {k['losses']}L  ·  Win rate {k['win_rate']}%",
            f"Best {inr(k['best'])}  ·  Worst {inr(k['worst'])}",
            "",
        ]
        for r in sorted(closed, key=lambda r: r["net_pnl"], reverse=True)[:10]:
            strat = f" · {escape(r['strategy'])}" if r["strategy"] else ""
            lines.append(f"{'🟢' if r['net_pnl'] > 0 else '🔴'} {escape(r['tradingsymbol'])} "
                         f"{r['direction'][0]} {inr(r['net_pnl'])}{strat}")
    open_n = sum(1 for r in trade_rows(db, account="live") if r["status"] == "OPEN")
    unreviewed = sum(1 for r in closed if not r["reviewed"])
    lines += ["", f"Open positions: {open_n}  ·  To review today: {unreviewed}"]
    return "\n".join(lines)


def week_bounds(day: date) -> tuple[date, date]:
    start = day - timedelta(days=day.weekday())  # Monday
    return start, start + timedelta(days=6)


def weekly_report(db: Session, day: date | None = None) -> str:
    day = day or now_ist().date()
    start, end = week_bounds(day)
    rows = trade_rows(db, start, end, "live")
    closed = _closed(rows)
    s = summary(rows)
    k = s["kpis"]
    lines = [f"📊 <b>Weekly summary (real trades) · {start:%d %b} – {min(end, day):%d %b %Y}</b>", _kite_line(db), ""]
    if not closed:
        lines.append("No closed trades this week.")
        return "\n".join(lines)

    prev = summary(trade_rows(db, start - timedelta(days=7), start - timedelta(days=1), "live"))["kpis"]
    vs = (f"  (last week {inr(prev['net_pnl'])}, {prev['win_rate']}%)" if prev["trades"] else "")
    pf = "–" if k["profit_factor"] is None else f"{k['profit_factor']:.2f}"
    lines += [
        f"Net P&amp;L: <b>{inr(k['net_pnl'])}</b>  ·  Win rate <b>{k['win_rate']}%</b>{vs}",
        f"Trades {k['trades']} ({k['wins']}W / {k['losses']}L)  ·  Charges {inr(k['charges'])}",
        f"Expectancy {inr(k['expectancy'])}/trade  ·  Profit factor {pf}",
        f"Avg win {inr(k['avg_win'])}  ·  Avg loss {inr(k['avg_loss'])}",
        f"Avg R {'–' if k['avg_r'] is None else str(k['avg_r']) + 'R'}  ·  Max drawdown {inr(k['max_drawdown'])}",
        f"Best trade {inr(k['best'])}  ·  Worst {inr(k['worst'])}",
    ]

    days = s["daily"]
    if days:
        best_d = max(days, key=lambda d: d["pnl"])
        worst_d = min(days, key=lambda d: d["pnl"])
        lines.append(f"Best day {date.fromisoformat(best_d['date']):%a} {inr(best_d['pnl'])}  ·  "
                     f"Worst day {date.fromisoformat(worst_d['date']):%a} {inr(worst_d['pnl'])}")

    table = strategy_stats(closed)["strategy_table"]  # sorted by net P&L
    tagged = [t for t in table if t["name"] != "Untagged"]
    lines += ["", "<b>Strategies</b>"]
    if tagged:
        best = tagged[0]
        lines.append(f"🏆 Best: <b>{escape(best['name'])}</b> {inr(best['net_pnl'])}, "
                     f"{best['win_rate']}% win, {inr(best['expectancy'])}/trade")
        if len(tagged) > 1 and tagged[-1]["net_pnl"] < 0:
            w = tagged[-1]
            lines.append(f"⚠️ Weakest: {escape(w['name'])} {inr(w['net_pnl'])}, {w['win_rate']}% win")
    for t in table[:6]:
        pf_t = "–" if t["profit_factor"] is None else f"{t['profit_factor']:.2f}"
        lines.append(f"• {escape(t['name'])}: {inr(t['net_pnl'])} · {t['trades']} trade{'s' if t['trades'] != 1 else ''} · "
                     f"{t['win_rate']}% · PF {pf_t}")
    if not tagged:
        lines.append("Tag your trades with a strategy to see which one works.")

    mistakes = [m for m in s["by_mistake"] if m["name"] != "No mistake" and m["pnl"] < 0][:3]
    if mistakes:
        lines += ["", "<b>Cost of mistakes</b>"]
        lines += [f"• {escape(m['name'])}: {inr(m['pnl'])} ({m['count']} trades)" for m in mistakes]

    planned = [r["followed_plan"] for r in closed if r["followed_plan"] is not None]
    plan = f"{round(100 * sum(planned) / len(planned))}%" if planned else "–"
    lines += ["", f"Plan followed: {plan}  ·  Unreviewed trades: {sum(1 for r in closed if not r['reviewed'])}"]
    return "\n".join(lines)


# ------------------------------------------------------------------ paper trading

def _pct(x) -> str:
    return "–" if x is None else f"{x:.0%}"


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def paper_stats(plans) -> dict:
    """Plan-vs-reality numbers for a set of finished paper plans."""
    from .paper import MODES, plan_result, shadow_R
    filled = [p for p in plans if p.filled_qty and p.status == "CLOSED"]
    res = {p.plan_id: plan_result(p) for p in filled}
    rs = [res[p.plan_id]["R_net"] for p in filled]
    return {
        "plans": len(plans), "filled": len(filled), "unfilled": len(plans) - len(filled),
        "t1_rate": _avg([1.0 if p.t1_time else 0.0 for p in filled]),
        "pred_t1": _avg([p.p_t1 for p in filled]),
        "sl_first": _avg([1.0 if p.first_hit == "sl" else 0.0 for p in filled]),
        "win_rate": _avg([1.0 if (r or 0) > 0 else 0.0 for r in rs]),
        "avg_R": _avg(rs),
        "days_t1": _avg([p.t1_session for p in filled if p.t1_time]),
        "pred_days_t1": _avg([p.exp_days_t1 for p in filled if p.t1_time]),
        "pnl": round(sum(res[p.plan_id]["realised"] or 0 for p in filled), 2),
        "shadow": {m: _avg([shadow_R(p)[m] for p in filled]) for m in MODES},
    }


def _stat_line(name: str, s: dict) -> str:
    pred = f" (pred {_pct(s['pred_t1'])})" if s["pred_t1"] is not None else ""
    avg_r = "–" if s["avg_R"] is None else f"{s['avg_R']:+.2f}R"
    return (f"• <b>{escape(name)}</b>: {s['filled']} trades · T1 {_pct(s['t1_rate'])}{pred} · "
            f"win {_pct(s['win_rate'])} · avg {avg_r} · {inr(s['pnl'])}")


def paper_daily_report(db: Session, led: dict | None = None, day: date | None = None) -> str:
    from .models import PaperPlan
    day = day or now_ist().date()
    start = datetime.combine(day, datetime.min.time())
    closed = db.query(PaperPlan).filter(PaperPlan.status == "CLOSED", PaperPlan.exit_time >= start).all()
    held = db.query(PaperPlan).filter(PaperPlan.status.in_(("OPEN", "T1_DONE"))).order_by(PaperPlan.symbol).all()
    lines = [f"🧪 <b>Paper trading · {day:%a %d %b %Y}</b>"]
    if led:
        lines.append(f"Entries {led['entries']} · T1 hits {led['t1_hits']} · exits {led['exits']}"
                     f"{' · errors ' + str(led['errors']) if led['errors'] else ''}")
        lines.append(f"Realised today <b>{inr(led['realised_today'])}</b> · open P&amp;L {inr(led['unrealised'])}")
        lines.append("Reconcile: ✅ all quantities match" if not led["check"]
                     else f"Reconcile: ⚠️ check {escape(', '.join(led['check']))}")
    from .paper import plan_result
    for p in closed:
        r = plan_result(p)
        rr = "" if r["R_net"] is None else f" {r['R_net']:+.2f}R"
        lines.append(f"{'🟢' if (r['realised'] or 0) > 0 else '🔴'} {escape(p.symbol)} [{escape(p.strategy)}] "
                     f"{p.exit_reason}{rr} {inr(r['realised'])}")
    if held:
        lines += ["", f"<b>Open ({len(held)})</b>"]
        for p in held:
            u = plan_result(p)["unrealised"]
            lines.append(f"• {escape(p.symbol)} [{escape(p.strategy)}] LTP {p.last_ltp or '–'} · stop {p.current_sl:,.2f}"
                         f"{' · T1 done' if p.status == 'T1_DONE' else ''} · {inr(u)}")
    lines.append("\nLedger CSV attached. /ledger to resend.")
    return "\n".join(lines)


def paper_weekly_report(db: Session, day: date | None = None) -> str:
    from collections import defaultdict
    from .models import PaperPlan
    from .paper import MODES
    day = day or now_ist().date()
    start, end = week_bounds(day)
    t0 = datetime.combine(start, datetime.min.time())
    t1 = datetime.combine(end, datetime.max.time())
    week = db.query(PaperPlan).filter(PaperPlan.status.in_(("CLOSED", "EXPIRED")),
                                      PaperPlan.updated_at >= t0, PaperPlan.updated_at <= t1).all()
    allp = db.query(PaperPlan).filter(PaperPlan.status.in_(("CLOSED", "EXPIRED"))).all()
    lines = [f"🧪📊 <b>Paper trading week · {start:%d %b} – {min(end, day):%d %b %Y}</b>"]
    if not week:
        lines.append("No paper trades finished this week.")
    else:
        w = paper_stats(week)
        days = "–" if w["days_t1"] is None else f"{w['days_t1']:.1f}"
        pdays = "" if w["pred_days_t1"] is None else f" (pred {w['pred_days_t1']:.1f})"
        lines += [_stat_line("This week", w),
                  f"Unfilled/expired: {w['unfilled']} · SL before T1: {_pct(w['sl_first'])} · "
                  f"sessions to T1 {days}{pdays}"]
        groups = defaultdict(list)
        for p in week:
            groups[p.strategy].append(p)
        lines += ["", "<b>By strategy</b>"] + [_stat_line(k, paper_stats(v)) for k, v in sorted(groups.items())]
    if allp:
        a = paper_stats(allp)
        lines += ["", "<b>Since the start</b>", _stat_line("All", a)]
        sh = " · ".join(f"{m} " + ("–" if a["shadow"][m] is None else f"{a['shadow'][m]:+.2f}R") for m in MODES)
        lines.append(f"After-T1 rule, same trades: {sh}")
        by_reg = defaultdict(list)
        for p in allp:
            by_reg[p.regime or "unknown"].append(p)
        lines += ["", "<b>T1 rate by market regime</b>"] + [_stat_line(k, paper_stats(v)) for k, v in sorted(by_reg.items())]
        by_kind = defaultdict(list)
        for p in allp:
            by_kind["Watchlist" if p.kind == "WL" else f"External: {p.source}"].append(p)
        if len(by_kind) > 1:
            lines += ["", "<b>Watchlist vs external</b>"] + [_stat_line(k, paper_stats(v)) for k, v in sorted(by_kind.items())]
    return "\n".join(lines)
