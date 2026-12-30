"""Pull data from Kite and (re)build the journal. Safe to run any number of times."""
import csv
import io
import json

from kiteconnect.exceptions import TokenException
from sqlalchemy.orm import Session

from . import kite_service
from .matcher import FillIn, build_round_trips
from .models import (Fill, FundsSnapshot, HoldingSnapshot, JournalTrade, Order,
                     PositionSnapshot, SyncLog)
from .timeutil import now_ist, parse_dt


def _raw(d) -> dict:
    return json.loads(json.dumps(d, default=str))


def _f(v):
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _log(db: Session, kind: str, status: str, records=None, message=None):
    db.add(SyncLog(run_at=now_ist(), kind=kind, status=status, records=records, message=message))
    db.commit()


def rebuild_journal(db: Session) -> int:
    fills = [FillIn(uid=f.uid, trade_id=f.trade_id, exchange=f.exchange, tradingsymbol=f.tradingsymbol,
                    product=f.product, transaction_type=f.transaction_type, quantity=f.quantity,
                    price=f.price, fill_time=f.fill_time, account=f.account or "live")
             for f in db.query(Fill).all()]
    trips = build_round_trips(fills)
    db.query(JournalTrade).delete()
    for t in trips:
        db.add(JournalTrade(**t.as_row()))
    db.commit()
    return len(trips)


def sync_kite(db: Session) -> dict:
    kite = kite_service.get_client(db)
    counts: dict = {}
    today = now_ist().date()
    try:
        orders = kite.orders() or []
        # The dividend buyer's purchases are long-term holdings: their own account keeps them out of the trading results.
        invest = {str(o["order_id"]) for o in orders if (o.get("tag") or "").startswith("DIVBUY")}
        for o in orders:
            db.merge(Order(
                order_id=str(o["order_id"]), exchange_order_id=o.get("exchange_order_id"),
                tradingsymbol=o["tradingsymbol"], exchange=o["exchange"], product=o.get("product"),
                variety=o.get("variety"), order_type=o.get("order_type"),
                transaction_type=o["transaction_type"], quantity=_f(o.get("quantity")) or 0,
                price=_f(o.get("price")), trigger_price=_f(o.get("trigger_price")),
                average_price=_f(o.get("average_price")), filled_quantity=_f(o.get("filled_quantity")),
                status=o.get("status"), status_message=o.get("status_message"), tag=o.get("tag"),
                order_time=parse_dt(o.get("order_timestamp")), raw=_raw(o)))
        counts["orders"] = len(orders)

        trades = kite.trades() or []
        for t in trades:
            uid = f'{t["exchange"]}:{t["trade_id"]}'
            db.merge(Fill(
                uid=uid, trade_id=str(t["trade_id"]), order_id=str(t.get("order_id")),
                exchange=t["exchange"], tradingsymbol=t["tradingsymbol"],
                instrument_token=t.get("instrument_token"), product=t.get("product"),
                transaction_type=t["transaction_type"], quantity=float(t["quantity"]),
                price=float(t["average_price"]),
                fill_time=parse_dt(t.get("fill_timestamp") or t.get("exchange_timestamp")
                                   or t.get("order_timestamp")) or now_ist(),
                source="kite", account="invest" if str(t.get("order_id")) in invest else "live", raw=_raw(t)))
        counts["fills"] = len(trades)

        positions = (kite.positions() or {}).get("net", [])
        db.query(PositionSnapshot).filter(PositionSnapshot.date == today).delete()
        for p in positions:
            db.add(PositionSnapshot(date=today, exchange=p["exchange"], tradingsymbol=p["tradingsymbol"],
                                    product=p.get("product") or "", quantity=_f(p.get("quantity")) or 0,
                                    average_price=_f(p.get("average_price")), last_price=_f(p.get("last_price")),
                                    pnl=_f(p.get("pnl")), m2m=_f(p.get("m2m"))))
        counts["positions"] = len(positions)

        holdings = kite.holdings() or []
        db.query(HoldingSnapshot).filter(HoldingSnapshot.date == today).delete()
        for h in holdings:
            db.add(HoldingSnapshot(date=today, exchange=h["exchange"], tradingsymbol=h["tradingsymbol"],
                                   isin=h.get("isin"),
                                   quantity=(_f(h.get("quantity")) or 0) + (_f(h.get("t1_quantity")) or 0),
                                   average_price=_f(h.get("average_price")), last_price=_f(h.get("last_price")),
                                   close_price=_f(h.get("close_price")), pnl=_f(h.get("pnl")),
                                   day_change_pct=_f(h.get("day_change_percentage"))))
        counts["holdings"] = len(holdings)

        eq = (kite.margins() or {}).get("equity", {}) or {}
        db.merge(FundsSnapshot(date=today, net=_f(eq.get("net")),
                               available_cash=_f((eq.get("available") or {}).get("cash")),
                               utilised=_f((eq.get("utilised") or {}).get("debits"))))
        db.commit()
        counts["journal_trades"] = rebuild_journal(db)
        _log(db, "kite", "ok", counts)
        return counts
    except TokenException as e:
        db.rollback()
        kite_service.disconnect(db)
        _log(db, "kite", "error", counts, f"Token expired/invalid: {e}")
        raise kite_service.NotConnected("Kite session expired. Please connect again.")
    except Exception as e:
        db.rollback()
        _log(db, "kite", "error", counts, str(e))
        raise


# ------------------------------------------------------------ Console CSV backfill

def _norm(k: str) -> str:
    return (k or "").strip().lower().replace(" ", "_")


def import_tradebook_csv(db: Session, content: bytes) -> dict:
    """Zerodha Console > Reports > Tradebook > Download CSV (one file per segment is fine).
    Expected columns: symbol, exchange, trade_type, quantity, price, trade_id, order_id,
    order_execution_time (or trade_date)."""
    text = content.decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(text))
    inserted = skipped = bad = 0
    existing = {u for (u,) in db.query(Fill.uid).all()}
    for row in reader:
        r = {_norm(k): (v or "").strip() for k, v in row.items() if k}
        sym = r.get("symbol") or r.get("tradingsymbol")
        side = (r.get("trade_type") or r.get("transaction_type") or "").upper()
        tid = r.get("trade_id")
        qty, price = _f(r.get("quantity")), _f(r.get("price"))
        ts = parse_dt(r.get("order_execution_time")) or parse_dt(r.get("trade_date"))
        if not (sym and side in ("BUY", "SELL") and tid and qty and price and ts):
            bad += 1
            continue
        exch = (r.get("exchange") or "NSE").upper()
        if exch in ("NSE", "BSE") and (r.get("segment") or "").upper() == "FO":
            exch = "NFO" if exch == "NSE" else "BFO"
        uid = f"{exch}:{tid}"
        if uid in existing:
            skipped += 1
            continue
        db.add(Fill(uid=uid, trade_id=tid, order_id=r.get("order_id"), exchange=exch, tradingsymbol=sym,
                    product=None, transaction_type=side, quantity=qty, price=price, fill_time=ts,
                    source="csv", account="live", raw=r))
        existing.add(uid)
        inserted += 1
    db.commit()
    counts = {"inserted": inserted, "skipped_duplicates": skipped, "bad_rows": bad,
              "journal_trades": rebuild_journal(db)}
    _log(db, "csv", "ok", counts)
    return counts


# ------------------------------------------------------------ OpenAlgo sandbox (paper account)

def sync_openalgo(db: Session, client=None) -> dict:
    """OpenAlgo tradebook -> paper fills, rebuild the journal, and tag paper trades with the
    plan's strategy (WL-<list>-<rule> / EXT-<source>), initial SL and T1 so R and the strategy
    table work like for live trades."""
    from .models import PaperPlan, Strategy, TradeReview
    from .openalgo_client import OpenAlgo
    oa = client or OpenAlgo()
    counts: dict = {}
    try:
        trades = oa.tradebook()
        for t in trades:
            oid = str(t.get("orderid") or t.get("order_id") or "")
            if not oid:
                continue
            ts = parse_dt(t.get("timestamp") or t.get("fill_timestamp")) or now_ist()
            if ts.year < 2000:
                ts = now_ist()
            db.merge(Fill(
                uid=f"openalgo:{oid}", trade_id=oid, order_id=oid, exchange=(t.get("exchange") or "NSE").upper(),
                tradingsymbol=t.get("symbol") or t.get("tradingsymbol"), product=t.get("product") or "CNC",
                transaction_type=(t.get("action") or t.get("transaction_type") or "").upper(),
                quantity=float(t.get("quantity") or 0), price=float(t.get("average_price") or t.get("price") or 0),
                fill_time=ts, source="openalgo", account="paper", raw=_raw(t)))
        counts["paper_fills"] = len(trades)
        db.commit()
        counts["journal_trades"] = rebuild_journal(db)

        # strategy + plan levels on each paper journal trade (via the order ids the executor saved)
        by_order = {}
        for p in db.query(PaperPlan).filter(PaperPlan.order_ids.isnot(None)).all():
            for oid in p.order_ids or []:
                by_order[f"openalgo:{oid}"] = p
        strategies = {s.name: s for s in db.query(Strategy).all()}
        tagged = 0
        for jt in db.query(JournalTrade).filter(JournalTrade.account == "paper").all():
            plan = next((by_order[u] for u in (jt.fill_uids or []) if u in by_order), None)
            if not plan:
                continue
            st = strategies.get(plan.strategy)
            if not st:
                st = Strategy(name=plan.strategy, active=True,
                              description=("Watchlist pipeline plan, after-T1 rule " + plan.after_t1)
                              if plan.kind == "WL" else f"External calls from {plan.source}",
                              rules=["Entry within the plan's window", "SL placed at fill",
                                     "Partial exit at T1", "After-T1 stop rule followed"])
                db.add(st)
                db.flush()
                strategies[st.name] = st
            rv = db.get(TradeReview, jt.key) or TradeReview(trade_key=jt.key)
            if rv.strategy_id is None:
                rv.strategy_id = st.id
            rv.stop_loss = rv.stop_loss or plan.sl
            rv.target = rv.target or plan.t1
            if rv.followed_plan is None:
                rv.followed_plan = True
            if rv.charges is None and jt.avg_entry:
                rv.charges = round(settings_cost_pct() / 100 * jt.avg_entry * jt.qty, 2)
            rv.updated_at = rv.updated_at or now_ist()
            db.add(rv)
            tagged += 1
        db.commit()
        counts["tagged"] = tagged
        _log(db, "openalgo", "ok", counts)
        return counts
    except Exception as e:
        db.rollback()
        _log(db, "openalgo", "error", counts, str(e))
        raise


def settings_cost_pct() -> float:
    from .config import settings
    return settings.round_trip_cost_pct
