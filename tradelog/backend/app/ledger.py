"""Daily paper-trading ledger, for checking by hand, plus the outcomes file the pipeline learns from.

<LEDGER_DIR>/<date>/
  ledger.csv     one row per plan that is open, waiting, or changed today (levels, fills, P&L, R)
  events.csv     every executor action today (time, LTP, order id, reason)
  reconcile.csv  quantity per symbol: executor vs paper fills synced from OpenAlgo vs OpenAlgo's books
  ledger.md      readable summary
<LEDGER_DIR>/paper_outcomes.csv   every finished plan (CLOSED / EXPIRED), all days
The VM's day-end script copies these to the data bucket (ledger/<date>/ and
market_data/trade_model/paper_outcomes.csv), then powers off.
"""
from __future__ import annotations

import csv
import logging
import os
from collections import defaultdict
from datetime import date, datetime

from sqlalchemy.orm import Session

from .config import settings
from .models import Fill, PaperEvent, PaperPlan, SyncLog
from .paper import LIVE, MODES, market_minutes, plan_result, shadow_R
from .timeutil import now_ist

log = logging.getLogger("ledger")

LEDGER_COLS = ["plan_id", "strategy", "kind", "source", "list", "symbol", "name", "status", "status_reason",
               "order_type", "entry", "max_buy", "sl", "t1", "t2", "qty", "qty_t1", "after_t1", "p_t1",
               "exp_days_t1", "regime", "M", "entry_price", "entry_time", "filled_qty", "open_qty", "current_sl",
               "exit_qty", "avg_exit", "exit_time", "exit_reason", "first_hit", "sessions_held", "last_ltp",
               "realised", "unrealised", "R_net", "mfe_R", "mae_R", "order_ids"]
OUTCOME_COLS = ["plan_id", "run_date", "symbol", "list", "strategy", "source", "after_t1", "entry", "max_buy", "sl",
                "t1", "t2", "p_t1", "exp_days_t1", "regime", "M", "filled", "entry_time", "exit_time", "hit_t1",
                "hit_sl", "hit_t2", "first_hit", "days_to_t1", "minutes_to_t1", "mfe_R", "mae_R", "R_net",
                "R_net_breakeven", "R_net_t1", "R_net_trail", "exit_reason", "status"]


def _iso(v):
    return v.isoformat(timespec="seconds") if isinstance(v, datetime) else (v.isoformat() if v else "")


def _write(path: str, cols: list[str], rows: list[dict]):
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow({k: _iso(v) if isinstance(v, (date, datetime)) else ("" if v is None else v)
                        for k, v in r.items()})


def ledger_row(p: PaperPlan) -> dict:
    res = plan_result(p)
    return {**{c: getattr(p, c, None) for c in LEDGER_COLS if hasattr(p, c)}, **res,
            "avg_exit": round(p.exit_value / p.exit_qty, 2) if p.exit_qty else None,
            "order_ids": " ".join(p.order_ids or [])}


def outcome_row(p: PaperPlan) -> dict:
    res, sh = plan_result(p), shadow_R(p)
    filled = bool(p.filled_qty)
    return {
        "plan_id": p.plan_id, "run_date": p.run_date, "symbol": p.symbol, "list": p.list, "strategy": p.strategy,
        "source": "paper" if p.kind == "WL" else "paper_ext", "after_t1": p.after_t1, "entry": p.entry,
        "max_buy": p.max_buy, "sl": p.sl, "t1": p.t1, "t2": p.t2, "p_t1": p.p_t1, "exp_days_t1": p.exp_days_t1,
        "regime": p.regime, "M": p.M, "filled": filled, "entry_time": p.entry_time, "exit_time": p.exit_time,
        "hit_t1": bool(p.t1_time) if filled else None, "hit_sl": p.first_hit == "sl" if filled else None,
        "hit_t2": bool(p.t2_time) if filled else None, "first_hit": p.first_hit or "none",
        "days_to_t1": p.t1_session if p.t1_time else None,
        "minutes_to_t1": market_minutes(p.entry_time, p.t1_time) if p.t1_time else None,
        "mfe_R": res["mfe_R"], "mae_R": res["mae_R"], "R_net": res["R_net"],
        **{f"R_net_{m}": sh[m] for m in MODES}, "exit_reason": p.exit_reason, "status": p.status,
    }


def write_outcomes(db: Session) -> str:
    os.makedirs(settings.ledger_dir, exist_ok=True)
    rows = [outcome_row(p) for p in db.query(PaperPlan).filter(PaperPlan.status.in_(("CLOSED", "EXPIRED")))
            .order_by(PaperPlan.run_date, PaperPlan.plan_id).all()]
    path = os.path.join(settings.ledger_dir, "paper_outcomes.csv")
    _write(path, OUTCOME_COLS, rows)
    return path


def reconcile(db: Session, client=None) -> list[dict]:
    """Shares per symbol from three places. Any difference is flagged for you to check."""
    execu = defaultdict(int)
    for p in db.query(PaperPlan).filter(PaperPlan.status.in_(("OPEN", "T1_DONE"))).all():
        execu[p.symbol] += p.open_qty
    fills = defaultdict(float)
    for f in db.query(Fill).filter(Fill.account == "paper").all():
        fills[f.tradingsymbol] += f.quantity if f.transaction_type == "BUY" else -f.quantity
    oa, oa_err = defaultdict(float), None
    if client is not None:
        try:
            for h in client.holdings() or []:
                oa[h.get("symbol") or h.get("tradingsymbol")] += float(h.get("quantity") or 0)
            for pos in client.positionbook() or []:
                if (pos.get("product") or "CNC").upper() == "CNC":
                    oa[pos.get("symbol")] += float(pos.get("quantity") or 0)
        except Exception as e:
            oa_err = str(e)
    rows = []
    for sym in sorted(set(execu) | {s for s, q in fills.items() if abs(q) > 1e-9} | {s for s, q in oa.items() if q}):
        e, f = execu.get(sym, 0), round(fills.get(sym, 0))
        o = None if (client is None or oa_err) else round(oa.get(sym, 0))
        ok = e == f and (o is None or o == e)
        rows.append({"symbol": sym, "executor_qty": e, "synced_fills_qty": f,
                     "openalgo_qty": "" if o is None else o, "status": "ok" if ok else "CHECK",
                     "note": oa_err or ("" if ok else "quantities differ: compare with the OpenAlgo tradebook")})
    return rows


def _eod_done(db: Session, day: date) -> bool:
    return db.query(SyncLog).filter(SyncLog.kind == "paper_eod", SyncLog.status == "ok",
                                    SyncLog.message == day.isoformat()).count() > 0


def write_ledger(db: Session, client=None, day: date | None = None) -> dict:
    day = day or now_ist().date()
    start = datetime.combine(day, datetime.min.time())
    folder = os.path.join(settings.ledger_dir, day.isoformat())
    os.makedirs(folder, exist_ok=True)
    plans = [p for p in db.query(PaperPlan).order_by(PaperPlan.status, PaperPlan.symbol).all()
             if p.status in LIVE or p.status == "AWAITING_APPROVAL" or (p.updated_at and p.updated_at >= start)]
    rows = [ledger_row(p) for p in plans]
    _write(os.path.join(folder, "ledger.csv"), LEDGER_COLS, rows)
    events = db.query(PaperEvent).filter(PaperEvent.time >= start).order_by(PaperEvent.time).all()
    _write(os.path.join(folder, "events.csv"), ["time", "plan_id", "kind", "side", "qty", "price", "ltp",
                                                 "order_id", "message"],
           [{c: getattr(e, c) for c in ("time", "plan_id", "kind", "side", "qty", "price", "ltp", "order_id",
                                        "message")} for e in events])
    rec = reconcile(db, client)
    _write(os.path.join(folder, "reconcile.csv"), ["symbol", "executor_qty", "synced_fills_qty", "openalgo_qty",
                                                    "status", "note"], rec)
    closed_today = [r for r in rows if r["status"] == "CLOSED" and r["exit_time"] and r["exit_time"] >= start]
    s = {
        "day": day.isoformat(), "folder": folder,
        "entries": sum(1 for e in events if e.kind == "FILL" and e.side == "BUY"),
        "exits": sum(1 for e in events if e.kind == "EXIT"),
        "t1_hits": sum(1 for e in events if e.kind == "T1"),
        "errors": sum(1 for e in events if e.kind == "ERROR"),
        "open": sum(1 for r in rows if r["status"] in ("OPEN", "T1_DONE")),
        "pending": sum(1 for r in rows if r["status"] == "PENDING"),
        "awaiting": sum(1 for r in rows if r["status"] == "AWAITING_APPROVAL"),
        "closed_today": len(closed_today),
        "realised_today": round(sum(r["realised"] or 0 for r in closed_today), 2),
        "unrealised": round(sum(r["unrealised"] or 0 for r in rows if r["unrealised"]), 2),
        "check": [r["symbol"] for r in rec if r["status"] != "ok"],
    }
    md = [f"# Paper ledger {day:%a %d %b %Y}", "",
          f"- entries {s['entries']} · T1 hits {s['t1_hits']} · exits {s['exits']} · errors {s['errors']}",
          f"- open {s['open']} · waiting for entry {s['pending']} · awaiting approval {s['awaiting']}",
          f"- realised today ₹{s['realised_today']:,.0f} (after slippage {settings.slippage_bps} bps and "
          f"charges {settings.round_trip_cost_pct}%) · unrealised ₹{s['unrealised']:,.0f}",
          f"- reconcile: {'all quantities match' if not s['check'] else 'CHECK ' + ', '.join(s['check'])}", "",
          "| symbol | strategy | status | entry | stop | T1 | T2 | open qty | LTP | realised | R |",
          "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        md.append(f"| {r['symbol']} | {r['strategy']} | {r['status']} | {r['entry_price'] or r['entry']} | "
                  f"{r['current_sl']} | {r['t1']} | {r['t2']} | {r['open_qty']} | {r['last_ltp'] or ''} | "
                  f"{'' if r['realised'] is None else round(r['realised'])} | {'' if r['R_net'] is None else r['R_net']} |")
    with open(os.path.join(folder, "ledger.md"), "w", encoding="utf-8") as f:
        f.write("\n".join(md) + "\n")
    return s


def mark_day_done(day: date | None = None) -> None:
    day = day or now_ist().date()
    try:
        os.makedirs(settings.state_dir, exist_ok=True)
        with open(os.path.join(settings.state_dir, f"day_done_{day:%Y-%m-%d}"), "w") as f:
            f.write(now_ist().isoformat())
    except Exception as e:
        log.warning("could not write the day-done marker: %s", e)


def day_end(db: Session, client=None, day: date | None = None) -> dict:
    """15:40: sync paper fills, close the day once, write the ledger and outcomes."""
    from .paper import end_of_day
    from .sync import sync_openalgo
    day = day or now_ist().date()
    out: dict = {}
    if client is not None:
        try:
            out["sync"] = sync_openalgo(db, client)
        except Exception as e:
            out["sync_error"] = str(e)
    if not _eod_done(db, day):
        out["eod"] = end_of_day(db, day)
        db.add(SyncLog(run_at=now_ist(), kind="paper_eod", status="ok", records=out["eod"], message=day.isoformat()))
        db.commit()
    out["ledger"] = write_ledger(db, client, day)
    out["outcomes"] = write_outcomes(db)
    return out
