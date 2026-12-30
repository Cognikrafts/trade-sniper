"""Dividend buyer: buys a little every trading day from the pipeline's two dividend buy lists. It never sells.

Money: what the owner adds is split. `dip_share_pct` goes to the dip fund, the rest waits and moves to the pot in equal parts over the
trading days left in the month (worked out again every day, so more money, less money and holidays just change the daily amount). The dip fund is only
spent on a stock that reached part 2 or 3 of its price plan. At most one order a day from each.

Practice (the default): nothing is sent. The order is judged the next morning on that day's real low and high.
Live (ACCUMULATE_LIVE=true): a CNC limit order on Kite. The row is saved BEFORE the order is sent and carries a tag, so an
order with an unclear answer is looked up, never sent twice, and blocks further buying until it is settled.
Practice and live keep separate money and orders (`mode`).
"""
import logging
import math
import threading
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from html import escape
from pathlib import Path

import yaml
from kiteconnect import exceptions as kx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import dividend_tracker, kite_service
from .config import settings
from .holidays import trading_day
from .models import AccumCash as Cash, AccumOrder as Buy, AccumState as State, Order, SyncLog

log = logging.getLogger("accumulator")
TAG = "DIVBUY"                                    # Kite order tag = TAG + row id; sync.py keeps these out of the trading journal
PENDING = ("NEW", "UNCLEAR", "OPEN")              # NEW = saved, not confirmed as sent (a crash in between leaves it here)
FINAL = ("COMPLETE", "CANCELLED", "REJECTED", "LAPSED")       # Kite's
LISTS = dividend_tracker.BUY
CLOSE = time(15, 30)
POTS = ("daily", "wait", "dip")                   # the pot, money waiting to reach it, the dip fund
_lock = threading.RLock()


class Blocked(Exception):
    """Buying is not safe or not possible now. The text goes to Telegram."""


@lru_cache
def config() -> dict:
    c = yaml.safe_load(Path(__file__).with_name("accumulate.yaml").read_text(encoding="utf-8"))
    if not 0 <= c["dip_share_pct"] < 100 or c["monthly_budget"] <= 0 or c["spread_min_days"] < 1:
        raise ValueError("accumulate.yaml: needs 0 <= dip_share_pct < 100, monthly_budget above 0 and spread_min_days of at least 1")
    if not 0 < c["min_order"] <= min(c["max_order"], c["max_dip_order"]) or max(c["max_order"], c["max_dip_order"]) > c["max_month"]:
        raise ValueError("accumulate.yaml: needs 0 < min_order <= max_order and max_dip_order <= max_month")
    return c


def mode() -> str:
    return "live" if settings.accumulate_live else "practice"


# ------------------------------------------------------------------ trading days

def previous_trading_day(d: date) -> date:
    d -= timedelta(days=1)
    while not trading_day(d):
        d -= timedelta(days=1)
    return d


def month_days(d: date) -> list[date]:
    return [x for i in range(monthrange(d.year, d.month)[1]) if trading_day(x := d.replace(day=i + 1))]


# ------------------------------------------------------------------ small state

def get_state(db: Session, key: str):
    s = db.get(State, key)
    return s.value if s else None


def set_state(db: Session, key: str, value):
    db.merge(State(key=key, value=value))
    db.commit()


# ------------------------------------------------------------------ money

def orders(db: Session, m: str) -> list[Buy]:
    return db.query(Buy).filter(Buy.mode == m).order_by(Buy.day, Buy.id).all()


def spent(o: Buy, c: dict) -> float:
    """Money an order has used, or holds back while it is pending."""
    if o.status == "FILLED":
        return o.filled_qty * o.avg_price + (o.charges or 0)
    return o.qty * o.limit_price * (1 + c["charges_pct"] / 100) if o.status in PENDING else 0.0


def balance(db: Session, m: str, pot: str, c: dict) -> float:
    put = sum(x.amount for x in db.query(Cash).filter(Cash.mode == m, Cash.pot == pot))
    return put - sum(spent(o, c) for o in orders(db, m) if o.pot == pot)


def plan(db: Session, m: str, now: datetime, c: dict) -> dict:
    """The waiting money and how it reaches the pot: `daily` on each of `days` trading days, from `first` to `until`."""
    d, wait = now.date(), balance(db, m, "wait", c)
    done = db.query(Cash).filter(Cash.mode == m, Cash.day == d, Cash.kind == "daily").first() is not None
    if done or not trading_day(d) or now.time() > _time(c["buy_until"]):
        d += timedelta(days=1)
        while not trading_day(d):
            d += timedelta(days=1)
    until = date.fromisoformat(get_state(db, f"until:{m}") or month_days(d)[-1].isoformat())
    days = max(1, _days(d, until))                                     # past the end (the VM was off): all of it now
    return {"waiting": wait, "first": d, "until": max(d, until), "days": days, "daily": max(0.0, round(wait, 2) if days == 1 else float(int(wait / days)))}


def _days(a: date, b: date) -> int:
    return sum(trading_day(a + timedelta(days=i)) for i in range((b - a).days + 1))


def _split(db: Session, m: str, amount: int, now: datetime, c: dict) -> int:
    """Records added money and sets the day until which it is spread. Returns the dip fund's part."""
    p = plan(db, m, now, c)
    end = month_days(p["first"])[-1]
    if _days(p["first"], end) < c["spread_min_days"]:
        end = month_days(end.replace(day=1) + timedelta(days=32))[-1]
    if p["waiting"] >= 1:
        end = max(end, p["until"])
    dip = round(amount * c["dip_share_pct"] / 100)
    _record(db, m, now.date(), {"wait": amount - dip, "dip": dip})
    db.merge(State(key=f"until:{m}", value=end.isoformat()))
    return dip


def _record(db: Session, m: str, day: date, parts: dict[str, float]):
    n = len({x.kind for x in db.query(Cash).filter(Cash.mode == m, Cash.day == day, Cash.kind.like("add%"))})
    db.add_all([Cash(mode=m, day=day, kind=f"add{n + 1}", pot=pot, amount=a) for pot, a in parts.items() if a])
    db.flush()


def added(db: Session, m: str, month: date) -> float:
    """What was added in that month (taken out again counts against it)."""
    return sum(x.amount for x in db.query(Cash).filter(Cash.mode == m, Cash.kind.like("add%")) if (x.day.year, x.day.month) == (month.year, month.month))


def credit(db: Session, now: datetime, c: dict, m: str):
    """Once a trading day: that day's part of the waiting money goes to the pot. Practice adds its own pretend money every month."""
    today = now.date()
    if m == "practice" and not added(db, m, today):
        _split(db, m, c["monthly_budget"], now, c)
    p = plan(db, m, now, c)
    if p["first"] == today and p["daily"] > 0:
        db.add_all([Cash(mode=m, day=today, kind="daily", pot="wait", amount=-p["daily"]), Cash(mode=m, day=today, kind="daily", pot="daily", amount=p["daily"])])
        db.flush()
    extra = balance(db, m, "dip", c) - c["dip_cap_months"] * c["monthly_budget"] * c["dip_share_pct"] / 100
    if extra >= 1 and not db.query(Cash).filter(Cash.mode == m, Cash.day == today, Cash.kind == "move").first():
        db.add_all([Cash(mode=m, day=today, kind="move", pot="dip", amount=-extra), Cash(mode=m, day=today, kind="move", pot="daily", amount=extra)])
    db.commit()


# ------------------------------------------------------------------ the rule (no database, no Kite)

def limit_price(close: float, part: float, c: dict) -> float:
    """At most limit_above_close_pct over the close and never over the part price, rounded down to a valid NSE price step."""
    p = min(close * (1 + c["limit_above_close_pct"] / 100), part)
    was = p * 1.25      # NSE sets a stock's step monthly from its month-end price: after a fall the wider step still applies (it fits the finer one too)
    step = 0.05 if was < 1000 else 0.1 if was < 5000 else 0.5 if was < 10000 else 1 if was < 20000 else 5
    return round(math.floor(p / step + 1e-9) * step, 2)


def _usable(p: dict, c: dict) -> bool:
    plan = p.get("plan")
    return bool(plan) and not plan.get("stopped") and (p.get("priority") or 0) >= c["min_priority"]


def chosen(picks: list[dict], held: set[str], c: dict) -> list[dict]:
    """Today's stocks with their share of the money (`share`, sums to 1), biggest share and highest priority first."""
    weight = lambda p: c["weights"][p.get("shortlist") or "other"]
    pool = [p for p in picks if p["signal"] in LISTS and _usable(p, c) and p["close"] <= p["plan"]["prices"][0]
            and limit_price(p["close"], p["plan"]["prices"][0], c) <= c["max_order"] and (p["symbol"] in held or len(held) < c["max_holdings"])]
    out, by_industry, new = [], {}, 0
    for p in sorted(pool, key=lambda p: (-weight(p), -p["priority"], p["symbol"])):
        n = by_industry.get(p.get("industry"), 0)
        fresh = p["symbol"] not in held
        if len(out) == c["max_stocks"] or n >= c["max_per_industry"] or (fresh and len(held) + new >= c["max_holdings"]):
            continue
        by_industry[p.get("industry")] = n + 1
        new += fresh
        out.append(p)
    total = sum(map(weight, out))
    return [{**p, "share": weight(p) / total} for p in out]


def _order(p: dict, part: int, want: float, money: float, c: dict, limit: float) -> dict | None:
    """About `want` rupees of p, at least min_order (whole shares) and at most `limit`, or None while `money` is short of that."""
    price = limit_price(p["close"], p["plan"]["prices"][part - 1], c)
    one = price * (1 + c["charges_pct"] / 100)
    most = min(int(money / one), int(limit / price))
    least = min(math.ceil(c["min_order"] / price), max(1, int(limit / price)))
    qty = max(least, int(want / one)) if most >= least else 0
    qty = min(qty, most)
    return {"symbol": p["symbol"], "industry": p.get("industry"), "part": part, "plan_start": p["plan"]["start"], "qty": qty,
            "limit_price": price, "close": p["close"]} if qty else None


def daily_order(stocks: list[dict], cost: dict[str, float], pot: float, c: dict, room: float = math.inf) -> dict | None:
    """The stock furthest below its share. If the pot cannot pay for it yet the answer is None: saving up, not something cheaper.
    `room` is what the monthly limit still allows; a bigger order is made smaller."""
    if not stocks or pot < c["min_order"]:
        return None
    total = sum(cost.get(p["symbol"], 0) for p in stocks) + pot
    gap = lambda p: p["share"] * total - cost.get(p["symbol"], 0)
    p = max(stocks, key=gap)
    return _order(p, 1, gap(p), min(pot, room), c, c["max_order"])


def dip_order(picks: list[dict], done: set[tuple], fund: float, c: dict, room: float = math.inf) -> dict | None:
    """The best stock that stands at part 2 or 3 of its plan. Each part of a plan is bought once."""
    for p in sorted(picks, key=lambda p: -(p.get("priority") or 0)):
        if p["signal"] not in (*LISTS, "BUY ZONE") or not _usable(p, c):
            continue
        part = sum(x is not None for x in p["plan"]["reached"])
        if part < 2 or p["close"] > p["plan"]["prices"][part - 1] or (p["symbol"], p["plan"]["start"], part) in done:
            continue
        o = _order(p, part, fund * c["dip_fraction"], min(fund, room), c, c["max_dip_order"])
        if o:
            return o
    return None


# ------------------------------------------------------------------ the day

def _time(s: str) -> time:
    return time(*map(int, s.split(":")))


def tick(db: Session, now: datetime):
    """Every few minutes in the buying window. Safe to repeat: the money of a day and its orders are each stored once."""
    with _lock:
        c, m, today = config(), mode(), now.date()
        if not c["enabled"] or not trading_day(today) or not _time(c["buy_from"]) <= now.time() <= _time(c["buy_until"]):
            return
        credit(db, now, c, m)
        _remember(db, dividend_tracker.load(), "live")
        try:
            _buy(db, now, c, m)
            reason = None
        except Blocked as e:
            reason = str(e)
        if (get_state(db, "blocked") or {}) != (new := {"day": today.isoformat(), "reason": reason, "mode": m}):
            set_state(db, "blocked", new)
        available(db, now)                                             # the day's balance is kept for when the login is gone


def _buy(db: Session, now: datetime, c: dict, m: str):
    today, data = now.date(), dividend_tracker.load()
    if data:
        _settle_practice(db, data, today, c)
    if m == "live":
        _settle_earlier(db, today, c)
        try:
            settle_today(db, now, cancel_open=False)                   # an unclear order may show up in Kite a little later
        except Exception as e:
            log.info("today's orders not checked: %s", e)
    if get_state(db, "paused"):
        raise Blocked("paused. Send /resume to go on")
    want = previous_trading_day(today)
    if not data or data.get("date") != want.isoformat():
        raise Blocked(f"the dividend list is not from {want:%d %b} (pipeline late or failed)")
    rows = orders(db, m)
    stuck = [o for o in rows if o.status in PENDING and (o.day < today or o.status != "OPEN")]
    if stuck:
        o = stuck[0]
        if o.day == today:
            raise Blocked(_unclear(o))
        raise Blocked(f"order {o.id} ({o.symbol}, {o.day:%d %b}) has no clear result. Look it up in Kite, then send /resolve {o.id} bought QTY PRICE, "
                      f"or /resolve {o.id} none")
    filled = [o for o in rows if o.status == "FILLED"]
    cost: dict[str, float] = {}
    for o in filled:
        cost[o.symbol] = cost.get(o.symbol, 0) + o.filled_qty * o.avg_price
    today_pots = {o.pot for o in rows if o.day == today}
    done = {(o.symbol, o.plan_start, o.part) for o in rows if o.status in ("FILLED", *PENDING)}
    dips = [p for p in data["picks"] if p["symbol"] in cost or len(cost) < c["max_holdings"]]
    full = None
    for pot in ("dip", "daily"):                                      # a fall is the rarer chance
        if pot in today_pots:
            continue
        money, room = balance(db, m, pot, c), c["max_month"] - _bought(db, m, today, c)
        rule = lambda room: (dip_order(dips, done, money, c, room) if pot == "dip" else
                             daily_order(chosen(data["picks"], set(cost), c), cost, money, c, room))
        o = rule(room)
        if not o and rule(math.inf):
            full = f"₹{c['max_month'] - room:,.0f} was bought this month and the monthly limit is ₹{c['max_month']:,} (max_month). The money waits for the next month"
        if o:
            _place(db, _client(db) if m == "live" else None, Buy(mode=m, day=today, pot=pot, status="NEW", filled_qty=0, created_at=now, **o), money, c)
    if full:
        raise Blocked(full)


def _bought(db: Session, m: str, day: date, c: dict) -> float:
    """Orders of that calendar month, charges included."""
    return sum(spent(o, c) for o in orders(db, m) if (o.day.year, o.day.month) == (day.year, day.month))


def _unclear(o: Buy) -> str:
    return f"the answer to today's order for {o.symbol} was unclear. It is looked up in Kite again until the close"


def _client(db: Session):
    try:
        return kite_service.get_client(db)
    except (kite_service.NotConnected, RuntimeError):
        raise Blocked("Kite is not connected today. Send /login")


def _free(kite) -> float:
    try:
        return float(kite.margins("equity")["net"])                    # no figure is an error, not ₹0
    except kx.TokenException:
        raise Blocked("the Kite login has expired. Send /login")
    except Exception as e:
        raise Blocked(f"Kite did not say how much money is free ({type(e).__name__})")


def _place(db: Session, kite, o: Buy, money: float, c: dict):
    value = o.qty * o.limit_price
    limit = c["max_dip_order"] if o.pot == "dip" else c["max_order"]
    if value > limit + 0.01 or value > money or _bought(db, o.mode, o.day, c) + value > c["max_month"]:      # a last look, whatever the rule above said
        raise Blocked(f"{o.symbol} for ₹{value:,.0f} would break a limit (order ₹{limit:,}, month ₹{c['max_month']:,}, money ₹{money:,.0f})")
    if kite:
        free = _free(kite)
        if free < value * (1 + c["charges_pct"] / 100):
            raise Blocked(f"only ₹{free:,.0f} free in Kite, {o.symbol} needs ₹{value:,.0f}")
    db.add(o)
    try:
        db.commit()                                                    # saved first: an order without a row could be sent twice
    except IntegrityError:
        db.rollback()
        return
    if not kite:
        o.status = "OPEN"
        db.commit()
        return
    try:
        o.order_id = str(kite.place_order(variety="regular", exchange="NSE", tradingsymbol=o.symbol, transaction_type="BUY", quantity=o.qty,
                                          product="CNC", order_type="LIMIT", price=o.limit_price, validity="DAY", tag=f"{TAG}{o.id}"))
        o.status = "OPEN"
    except kx.TokenException:
        db.delete(o)                                                   # refused at the door: try again after the login
        db.commit()
        raise Blocked("the Kite login has expired. Send /login")
    except (kx.InputException, kx.OrderException, kx.PermissionException) as e:
        o.status, o.reason = "REJECTED", str(e)[:300]
    except Exception as e:                                             # timeout, bad gateway ...: it may have arrived
        log.warning("order %s for %s has an unclear answer: %s", o.id, o.symbol, e)
        o.status, o.reason = "UNCLEAR", f"{type(e).__name__}: {e}"[:300]
    db.commit()
    if o.status == "UNCLEAR":
        raise Blocked(_unclear(o))


# ------------------------------------------------------------------ results

def _finish(o: Buy, today: date, qty: float, price: float | None, reason: str | None, c: dict, kite=None):
    o.settled_on = today
    if qty and price:
        o.status, o.filled_qty, o.avg_price = "FILLED", int(qty), float(price)
        o.charges = _charges(o, kite) if kite else None
        if o.charges is None:
            o.charges = round(o.filled_qty * o.avg_price * c["charges_pct"] / 100, 2)
        o.reason = f"{o.filled_qty} of {o.qty} filled" if o.filled_qty < o.qty else None
    else:
        o.status, o.reason = "REJECTED" if reason and reason.startswith("rejected") else "CANCELLED", reason


def _charges(o: Buy, kite) -> float | None:
    """Kite's own calculation; None = use the estimate."""
    try:
        note = kite.get_virtual_contract_note([{"order_id": o.order_id, "exchange": "NSE", "tradingsymbol": o.symbol, "transaction_type": "BUY",
                                                "variety": "regular", "product": "CNC", "order_type": "LIMIT", "quantity": o.filled_qty,
                                                "average_price": o.avg_price}])
        return round(float(note[0]["charges"]["total"]), 2)
    except Exception as e:
        log.info("no contract note for order %s: %s", o.id, e)
        return None


def _settle_practice(db: Session, data: dict, today: date, c: dict):
    """The order's day is in the pipeline's file the next morning. Filled if the price went down to the limit. The price paid is the
    limit, or the day's high when all trading was below it: never better than what was possible."""
    day = date.fromisoformat(data["date"])
    for o in orders(db, "practice"):
        if o.status not in PENDING or day < o.day:
            continue
        t = data["track"].get(o.symbol) if day == o.day else None
        if t and (t.get("low") or t["close"]) <= o.limit_price:
            _finish(o, today, o.qty, min(o.limit_price, t.get("high") or o.limit_price), None, c)
        else:
            _finish(o, today, 0, None, "the price stayed above the limit" if t else "no prices for that day", c)
    db.commit()


def _from_kite(o: Buy, today: date, row, c: dict, kite=None):
    """row = one entry of kite.orders(), or the copy sync.py stored."""
    get = row.get if isinstance(row, dict) else lambda k: getattr(row, k, None)
    why = get("status_message") or ""
    o.order_id = o.order_id or str(get("order_id"))
    _finish(o, today, get("filled_quantity") or 0, get("average_price"), f"rejected: {why}" if get("status") == "REJECTED" else why or "not filled by the end of the day", c, kite)


def _settle_earlier(db: Session, today: date, c: dict):
    """Orders of earlier days that were still pending. Kite only lists today's orders, so this uses the copy the evening sync stored."""
    for o in orders(db, "live"):
        if o.status not in PENDING or o.day >= today:
            continue
        synced = db.query(SyncLog).filter(SyncLog.kind == "kite", SyncLog.status == "ok", SyncLog.run_at >= datetime.combine(o.day, CLOSE),
                                          SyncLog.run_at < datetime.combine(o.day + timedelta(days=1), time(0))).first()
        if not synced:
            continue
        row = db.query(Order).filter(Order.order_id == o.order_id if o.order_id else Order.tag == f"{TAG}{o.id}").first()
        _from_kite(o, today, row, c) if row else _finish(o, today, 0, None, "it never reached Kite", c)
    db.commit()


def settle_today(db: Session, now: datetime, cancel_open: bool = True):
    """15:20 onwards, live: record what was filled and cancel the rest. The money goes back to the pot by itself."""
    with _lock:
        c, today = config(), now.date()
        waiting = [o for o in orders(db, "live") if o.day == today and o.status in PENDING]
        if not waiting:
            return
        kite = kite_service.get_client(db)
        find = lambda book, o: next((r for r in book if str(r.get("order_id")) == o.order_id or r.get("tag") == f"{TAG}{o.id}"), None)
        book = kite.orders() or []
        for o in waiting:
            row = find(book, o)
            if row and row.get("status") not in FINAL and cancel_open:
                try:
                    kite.cancel_order("regular", row["order_id"])
                except Exception as e:                                 # often: it was filled a moment ago
                    log.info("cancel of order %s: %s", o.id, e)
                row = find(kite.orders() or [], o)
            if row and row.get("status") in FINAL:
                _from_kite(o, today, row, c, kite)
            elif row:
                o.order_id, o.status = str(row["order_id"]), "OPEN"
            elif now.time() >= CLOSE:
                _finish(o, today, 0, None, "it never reached Kite", c)
            db.commit()


def resolve(db: Session, words: list[str], now: datetime) -> str:
    """/resolve ID none | /resolve ID bought QTY PRICE: the owner looked an unclear order up in Kite."""
    with _lock:
        o = db.get(Buy, int(words[0])) if words and words[0].isdigit() else None
        if not o or o.mode != "live" or o.status not in PENDING or o.day >= now.date():
            return "No unclear order with that number."
        try:
            what = words[1].lower()
            qty, price = (0, None) if what == "none" else (int(words[2]), float(words[3])) if what == "bought" else (None, None)
        except (IndexError, ValueError):
            qty = None
        if qty is None or not 0 <= qty <= o.qty or (qty and not 0 < price <= o.limit_price + 0.001):
            return f"Use /resolve {o.id} none, or /resolve {o.id} bought QTY PRICE (at most {o.qty} shares, at most ₹{o.limit_price:,.2f})."
        _finish(o, now.date(), qty, price, "not bought (your answer)", config())
        db.commit()
        return f"Order {o.id}, {escape(o.symbol)}: recorded as {f'{qty} bought at ₹{price:,.2f}' if qty else 'not bought'}."


def pause(db: Session, on: bool, now: datetime) -> str:
    with _lock:
        set_state(db, "paused", on)
        if not on:
            return "▶️ Dividend buyer is running again."
        try:
            settle_today(db, now)
        except Exception as e:
            log.warning("pause: open order not settled: %s", e)
        left = [o for o in orders(db, "live") if o.day == now.date() and o.status in PENDING]
        return "⏸ Dividend buyer paused: no new orders until /resume." + (
            f"\n⚠️ Today's order for {', '.join(escape(o.symbol) for o in left)} could not be cancelled. Cancel it in Kite if you don't want it." if left else "")


# ------------------------------------------------------------------ extra money

def _counted(db: Session, c: dict) -> float:
    """Real money that was added and not spent yet."""
    return sum(max(0.0, balance(db, "live", pot, c)) for pot in POTS)


def available(db: Session, now: datetime) -> dict:
    """The free cash in Kite now. Without a login: the last known amount and its time. Reading only, also in practice."""
    old = get_state(db, "cash") or {"free": None, "at": None}
    try:
        cash, why = {"free": _free(_client(db)), "at": now.isoformat(timespec="minutes")}, None
        if cash != old:
            set_state(db, "cash", cash)
    except Blocked as e:
        cash, why = old, str(e)
    counted = _counted(db, config()) if mode() == "live" else 0.0
    short = math.ceil(counted - cash["free"]) if cash["free"] is not None else 0
    return {**cash, "current": why is None, "why": why, "short": short if short >= config()["short_alert_from"] else 0}


def cash_alert(db: Session, now: datetime, send) -> bool:
    """Real money added here that is no longer in Kite: told once a day with the amount to put back, and once when it fits again.
    The usual reason is the broker's settlement, which returns unused money to the bank."""
    with _lock:
        c, today = config(), now.date().isoformat()
        if mode() != "live" or not c["enabled"] or not trading_day(now.date()) or now.time() < _time(c["buy_from"]):
            return False
        told, k = get_state(db, "short_told"), available(db, now)
        if not k["current"] or (told == today if k["short"] else not told):
            return False
        text = (f"⚠️ <b>₹{k['short']:,} is missing in Kite</b>\n"
                f"You added money here that should still be there: ₹{k['free'] + k['short']:,.0f}. Kite has ₹{k['free']:,.0f} free.\n"
                "Either Zerodha returned unused money to your bank (settlement, around the first Friday of Jan, Apr, Jul and Oct) or another trade used it.\n"
                f"• To go on as planned: add ₹{k['short']:,} in Kite. No /addmoney, it is already counted.\n"
                f"• To go on with less: /addmoney -{k['short']}" if k["short"] else
                "✅ Kite holds all the money you added here again.")
        if not send(text):
            return False
        set_state(db, "short_told", today if k["short"] else None)
        return True


def funds(db: Session, now: datetime) -> dict:
    """How much can be added: the free cash in Kite that was not added before."""
    if mode() != "live":
        raise Blocked("real orders are off. Money can be added once they are on; practice uses its own pretend money")
    free, counted = _free(_client(db)), _counted(db, config())
    return {"free": free, "counted": counted, "can_add": max(0, math.floor(free - counted))}


def add_money(db: Session, amount: int, now: datetime) -> str:
    """Money for the buyer, any amount and any number of times. A negative amount takes money out again (a typing mistake)."""
    with _lock:
        c, m, today = config(), "live", now.date()
        if amount == 0:
            raise Blocked("the amount is 0")
        f = funds(db, now)
        if amount > 0 and f["counted"] - f["free"] >= c["short_alert_from"]:
            raise Blocked(f"₹{math.ceil(f['counted'] - f['free']):,} of the money you added before is missing in Kite. Put that back in Kite first, without /addmoney: "
                          "it is already counted. Only money beyond that is new")
        if amount > f["can_add"]:
            raise Blocked(f"only ₹{f['can_add']:,} can be added: ₹{f['free']:,.0f} is free in Kite and ₹{f['counted']:,.0f} of it was added before")
        if amount > 0:
            dip = _split(db, m, amount, now, c)
            lines = [f"✅ ₹{amount:,} added: ₹{amount - dip:,} for daily buying" + (f", ₹{dip:,} to the dip fund." if dip else ".")]
        else:
            _take_out(db, -amount, today, c)
            lines = [f"✅ ₹{-amount:,} taken out."]
        db.commit()
        lines.append(plan_text(plan(db, m, now, c)))
        if amount > 0 and added(db, m, today) > c["max_month"]:
            lines.append(f"⚠️ At most ₹{c['max_month']:,} is bought in a month (max_month). The rest waits for the next month.")
        return "\n".join(lines)


def _take_out(db: Session, amount: float, today: date, c: dict):
    """The dip fund gives its share, the waiting money the rest, then the pot, then what is left of the dip fund."""
    have = {pot: max(0, math.floor(balance(db, "live", pot, c))) for pot in POTS}
    if amount > sum(have.values()):
        raise Blocked(f"only ₹{sum(have.values()):,} is left to take out")
    out = {"dip": min(have["dip"], round(amount * c["dip_share_pct"] / 100))}
    for pot in ("wait", "daily"):
        out[pot] = min(have[pot], amount - sum(out.values()))
    out["dip"] += amount - sum(out.values())
    _record(db, "live", today, {pot: -a for pot, a in out.items()})


def plan_text(p: dict) -> str:
    if p["waiting"] < 1:
        return "No money is waiting for the pot."
    return (f"₹{p['daily']:,.0f} goes to the pot on each of {p['days']} trading days, {p['first']:%d %b} to {p['until']:%d %b}." if p["days"] > 1 else
            f"₹{p['daily']:,.0f} goes to the pot on {p['first']:%d %b}.")


def add_money_text(db: Session, args: list[str], now: datetime) -> str:
    """/addmoney AMOUNT. Without an amount: how much can be added."""
    try:
        if not args:
            f = funds(db, now)
            return f"₹{f['can_add']:,} can be added (₹{f['free']:,.0f} free in Kite). Send for example /addmoney 5000"
        text = "".join(args).replace(",", "").replace("₹", "")
        if not text.removeprefix("-").isdecimal() or len(text) > 9:
            return "Use /addmoney AMOUNT in whole rupees, e.g. /addmoney 5000"
        return add_money(db, int(text), now)
    except Blocked as e:
        return f"⛔ Not changed: {escape(str(e))}"


# ------------------------------------------------------------------ what it owns

def holdings(db: Session, m: str, data: dict | None) -> list[dict]:
    """Per stock: shares now (splits and bonuses counted), cost, value, every dividend since each purchase, and the yield on the price paid.
    `year_income` is a normal year's dividend (the pipeline's careful estimate, `dps_year`) on the shares owned now."""
    c, data = config(), data or {"picks": [], "track": {}, "date": None}
    track = {**(get_state(db, "seen") or {}), **{s: {**t, "asof": data["date"]} for s, t in data["track"].items()}}
    picks, out = {p["symbol"]: p for p in data["picks"]}, {}
    for o in orders(db, m):
        if o.status != "FILLED":
            continue
        h = out.setdefault(o.symbol, {"symbol": o.symbol, "industry": o.industry, "units": 0.0, "cost": 0.0, "charges": 0.0, "dividends": 0.0, "buys": 0, "check": None,
                                      "first_day": o.day.isoformat(), "paid": {}})
        t = track.get(o.symbol)
        units, cash, paid, warning = dividend_tracker._follow(t["actions"], o.day, date.fromisoformat(t["asof"])) if t else (1.0, 0.0, [], None)
        for x in paid:
            row = h["paid"].setdefault(x["ex"], {})            # a normal and a special dividend can share an ex-date
            row["amount"] = row.get("amount", 0) + x["per_first_share"] * o.filled_qty
        h["units"] += units * o.filled_qty
        h["dividends"] += cash * o.filled_qty
        h["cost"] += o.filled_qty * o.avg_price
        h["charges"] += o.charges or 0
        h["buys"] += 1
        h["check"] = h["check"] or warning
    shares = {p["symbol"]: p["share"] for p in chosen(data["picks"], set(out), c)}
    total = sum(h["cost"] for h in out.values())
    for s, h in out.items():
        t, p = track.get(s), picks.get(s)
        h["payments"] = [{"symbol": s, "ex": ex, "amount": round(x["amount"], 2)} for ex, x in h.pop("paid").items()]
        year = t["dps_year"] * h["units"] if t and t.get("dps_year") is not None else None
        h.update(price=t["close"] if t else None, value=t["close"] * h["units"] if t else None, avg_cost=h["cost"] / h["units"],
                 received_pct=100 * h["dividends"] / h["cost"], year_income=year,
                 yield_on_cost_pct=100 * year / h["cost"] if year is not None else None,
                 next_ex=p.get("next_ex") if p else None, next_ex_announced=bool(p and p.get("next_ex_announced")),
                 share_pct=100 * h["cost"] / total, target_pct=100 * shares[s] if s in shares else None,
                 signal=p["signal"] if p else dividend_tracker.OFF if t and t.get("off") else None,
                 why=p.get("why") if p else t.get("off") if t else None)
    return sorted(out.values(), key=lambda h: -h["cost"])


def _remember(db: Session, data: dict | None, m: str):
    """The last figures of each stock it owns, for a day on which the list has none (not traded, or the pipeline failed)."""
    held = {o.symbol for o in orders(db, m) if o.status == "FILLED"}
    if data and held:
        old = get_state(db, "seen") or {}
        new = {**old, **{s: {**data["track"][s], "asof": data["date"]} for s in held if s in data["track"]}}
        if new != old:
            set_state(db, "seen", new)


def _added_rows(db: Session, m: str) -> list[dict]:
    """Every time money was added or taken out, latest first."""
    rows: dict[tuple, float] = {}
    for x in db.query(Cash).filter(Cash.mode == m, Cash.kind.like("add%")):
        k = (x.day.isoformat(), int(x.kind[3:]))
        rows[k] = rows.get(k, 0) + x.amount
    return [{"day": day, "amount": a} for (day, _), a in sorted(rows.items(), reverse=True)]


def passbook(db: Session, m: str) -> dict:
    """Money in and out with what was left after each step. added - spent - charges = left, of which `reserved` is held by an open order.
    Moves between the waiting money, the pot and the dip fund are not in it: they change nothing in total."""
    rows = [(x["day"], 0, {"what": "added" if x["amount"] > 0 else "taken out", "amount": x["amount"]}) for x in _added_rows(db, m)[::-1]]
    done = orders(db, m)
    rows += [(o.day.isoformat(), 1, {"what": "bought", "symbol": o.symbol, "qty": o.filled_qty, "price": o.avg_price, "from": o.pot, "charges": o.charges or 0,
                                     "amount": -spent(o, config())}) for o in done if o.status == "FILLED"]
    left, entries, months = 0.0, [], {}
    for day, _, e in sorted(rows, key=lambda r: r[:2]):
        left += e["amount"]
        entries.append({"day": day, **e, "left": left})
        k = months.setdefault(day[:7], {"month": day[:7], "added": 0.0, "spent": 0.0, "charges": 0.0})
        fee = e.get("charges", 0)
        k["added"] += e["amount"] if e["what"] != "bought" else 0
        k["spent"] += -e["amount"] - fee if e["what"] == "bought" else 0
        k["charges"] += fee
        k["left"] = left
    total = {key: sum(k[key] for k in months.values()) for key in ("added", "spent", "charges")}
    return {**total, "left": left, "reserved": sum(spent(o, config()) for o in done if o.status in PENDING),
            "months": list(months.values())[::-1], "entries": entries[::-1][:200]}


def overview(db: Session, now: datetime, m: str | None = None) -> dict:
    """The tab asks for m="live": only real purchases are tracked there, practice never shows up in it."""
    c, m, data = config(), m or mode(), dividend_tracker.load()
    hold, p = holdings(db, m, data), plan(db, m, now, c)
    held = {h["symbol"] for h in hold}
    blocked = get_state(db, "blocked") or {}
    valued = [h for h in hold if h["value"] is not None]
    known = len(valued) == len(hold)
    invested = sum(h["cost"] for h in hold)
    year = None if any(h["year_income"] is None for h in hold) else sum(h["year_income"] for h in hold)      # unknown, not too low
    payments = sorted((x for h in hold for x in h.pop("payments")), key=lambda x: (x["ex"], x["symbol"]), reverse=True)
    return {"mode": m, "live": settings.accumulate_live, "enabled": c["enabled"], "paused": bool(get_state(db, "paused")), "monthly_budget": c["monthly_budget"],
            "added_month": added(db, m, now.date()), "waiting": p["waiting"], "daily_amount": p["daily"] if p["waiting"] >= 1 else 0, "days_left": p["days"],
            "first": p["first"].isoformat(), "until": p["until"].isoformat(), "pot": balance(db, m, "daily", c), "dip_fund": balance(db, m, "dip", c),
            "blocked": blocked.get("reason") if (blocked.get("day"), blocked.get("mode")) == (now.date().isoformat(), m) else None,
            "year_income": year, "yield_on_cost_pct": 100 * year / invested if invested and year is not None else None, "payments": payments,
            "received_pct": 100 * sum(h["dividends"] for h in hold) / invested if invested else None, "invested": invested,
            "charges": sum(h["charges"] for h in hold), "dividends": sum(h["dividends"] for h in hold),
            "value": sum(h["value"] for h in hold) if known else None, "holdings": hold,
            "money": passbook(db, m),
            "next": [{"symbol": p["symbol"], "target_pct": 100 * p["share"]} for p in chosen(data["picks"] if data else [], held, c) if p["symbol"] not in held],
            "orders": [{"id": o.id, "day": o.day.isoformat(), "pot": o.pot, "symbol": o.symbol, "part": o.part, "qty": o.qty, "limit_price": o.limit_price, "status": o.status,
                        "filled_qty": o.filled_qty, "avg_price": o.avg_price, "charges": o.charges, "reason": o.reason} for o in orders(db, m)[::-1][:30]]}


# ------------------------------------------------------------------ Telegram

def _line(o: Buy) -> str:
    s, what = escape(o.symbol), " from the dip fund" if o.pot == "dip" else ""
    if o.status == "FILLED":
        return f"✅ {s}: bought {o.filled_qty} at ₹{o.avg_price:,.2f} = ₹{o.filled_qty * o.avg_price:,.0f}{what}" + (f" ({o.reason})" if o.reason else "")
    if o.status in PENDING:
        return f"🕒 {s}: {o.qty} at ₹{o.limit_price:,.2f} or less{what}, result not known yet"
    return f"▫️ {s}: not bought, {escape(o.reason or o.status.lower())}"


def _month_text(db: Session, today: date, c: dict, m: str) -> str | None:
    end = today.replace(day=1) - timedelta(days=1)
    rows = [o for o in orders(db, m) if o.status == "FILLED" and (o.day.year, o.day.month) == (end.year, end.month)]
    if not rows:
        return None
    value, fees = sum(o.filled_qty * o.avg_price for o in rows), sum(o.charges or 0 for o in rows)
    pct = 100 * fees / value
    return (f"📅 {end:%B}: ₹{value:,.0f} in {len(rows)} purchases, charges ₹{fees:,.0f} ({pct:.2f}%)"
            + (" ⚠️ higher than expected" if pct > c["charges_warn_pct"] else ""))


def _failing(db: Session, m: str) -> tuple[list[str], dict]:
    """Stocks it owns that newly fail a check. A price that is only too high now (NEAR, WAIT) is no news."""
    bad = {h["symbol"]: h["why"] or h["signal"] for h in holdings(db, m, dividend_tracker.load())
           if h["signal"] in ("REJECT", "CAUTION") or (h["signal"] == dividend_tracker.OFF and "missed" in (h["why"] or ""))}
    old = (get_state(db, "failing") or {}).get(m, [])
    return [f"⚠️ {escape(s)}: buying stopped, {escape(w)}" for s, w in bad.items() if s not in old], {m: sorted(bad)}


def day_message(db: Session, now: datetime, send) -> bool:
    """Once a day, and only when there is something to say. `send(text) -> bool`."""
    c, m, today = config(), mode(), now.date()
    if not c["enabled"] or not trading_day(today) or get_state(db, "told") == [today.isoformat(), m]:
        return False
    # A practice order has no result until the next morning: one message with the result is enough.
    lines = [_line(o) for o in orders(db, m) if today in (o.day, o.settled_on) and not (m == "practice" and o.status in PENDING)]
    blocked = get_state(db, "blocked") or {}
    full = "(max_month)" in (blocked.get("reason") or "") and get_state(db, "told_full") == f"{today:%Y-%m}"      # said once a month
    if (blocked.get("day"), blocked.get("mode")) == (today.isoformat(), m) and blocked.get("reason") and not get_state(db, "paused") and not full:
        lines.append(f"⛔ No {'more ' if lines else ''}buying today: {escape(blocked['reason'])}")
    # Practice only reports its orders: holdings, yields and monthly totals are kept for real purchases.
    warnings, failing = _failing(db, m) if m == "live" else ([], {})
    first = get_state(db, "month_told") != [f"{today:%Y-%m}", m]
    month = _month_text(db, today, c, m) if first and m == "live" else None
    lines += warnings + ([month] if month else [])
    ask = m == "live" and not added(db, m, today) and balance(db, m, "wait", c) < 1 and get_state(db, "asked") != f"{today:%Y-%m}"
    if ask:
        lines.append(f"💡 No money added for {today:%B} yet. Your plan is ₹{c['monthly_budget']:,}: add it in Kite, then send /addmoney {c['monthly_budget']}")
    if not lines:
        return False
    text = "\n".join([f"🛒 <b>Dividend buyer</b>{' (practice, no real order)' if m == 'practice' else ''}", *lines, status_line(db, c, m, now)])
    if not send(text):
        return False
    set_state(db, "told", [today.isoformat(), m])
    if any("(max_month)" in x and "⛔" in x for x in lines):
        set_state(db, "told_full", f"{today:%Y-%m}")
    if ask:
        set_state(db, "asked", f"{today:%Y-%m}")
    set_state(db, "failing", {**(get_state(db, "failing") or {}), **failing})
    if first:
        set_state(db, "month_told", [f"{today:%Y-%m}", m])
    return True


def status_line(db: Session, c: dict, m: str, now: datetime) -> str:
    p, k = plan(db, m, now, c), available(db, now)
    text = f"Pot ₹{balance(db, m, 'daily', c):,.0f} · dip fund ₹{balance(db, m, 'dip', c):,.0f}"
    if p["waiting"] >= 1:
        text += f"\nWaiting ₹{p['waiting']:,.0f}: ₹{p['daily']:,.0f} a day until {p['until']:%d %b}"
    if k["free"] is not None:
        text += f"\nFree in Kite: ₹{k['free']:,.0f}" + ("" if k["current"] else f" (on {datetime.fromisoformat(k['at']):%d %b %H:%M})")
    if k["short"]:
        text += f"\n⚠️ That is ₹{k['short']:,} less than the money you added here. Add it in Kite (no /addmoney needed)."
    return text


def status_message(db: Session, now: datetime) -> str:
    v = overview(db, now)
    state = "off" if not v["enabled"] else "paused" if v["paused"] else "running"
    lines = [f"🛒 <b>Dividend buyer</b>: {state}, {'practice, no real orders' if v['mode'] == 'practice' else 'REAL orders'}", status_line(db, config(), v["mode"], now),
             f"Invested ₹{v['invested']:,.0f}" + (f", now worth ₹{v['value']:,.0f}" if v["value"] is not None else "") + f", dividends ₹{v['dividends']:,.0f}"
             + (f", yearly yield on cost {v['yield_on_cost_pct']:.1f}%" if v["yield_on_cost_pct"] is not None else "")]
    k = v["money"]
    lines.insert(2, f"Added ₹{k['added']:,.0f} − spent ₹{k['spent'] + k['charges']:,.0f} (charges ₹{k['charges']:,.0f}) = left ₹{k['left']:,.0f}")
    lines += [f"• {escape(h['symbol'])}: {h['units']:g} shares, ₹{h['cost']:,.0f}" for h in v["holdings"]]
    if v["blocked"]:
        lines.append(f"⛔ {escape(v['blocked'])}")
    return "\n".join(lines)
