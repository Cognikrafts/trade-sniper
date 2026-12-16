"""Paper executor: trades the watchlist plans (and approved external calls) in OpenAlgo's sandbox.

Daily flow (IST, trading days; the VM only runs on trading days)
  07:30-15:00  load_watchlist(): as soon as the pipeline's plan for the previous trading day is
               ready, its TAKE / TAKE_REDUCED rows become PENDING plans (no approval needed) and
               the "Today's paper calls" message goes to Telegram (by 09:00, or a warning at 08:55).
  09:15-15:29  tick() every minute, from LTP:
                 PENDING  MARKET   buy while LTP <= max_buy (one session)
                          LIMIT    buy when LTP <= entry           (entry_window sessions)
                          BUY-STOP buy when entry <= LTP <= cap    (entry_window sessions)
                          price at/below SL first -> CANCELLED (setup broken)
                 OPEN     LTP <= stop -> sell all; LTP >= T1 -> sell qty_t1; then LTP >= T2 -> sell the rest
                 15:20    time exit after paper_max_hold sessions
  15:40        end_of_day(): count sessions, expire unfilled orders, move the stop for the next
               session by the plan's after-T1 rule (breakeven / t1 / trail), like the pipeline's model:
               the protective stop starts the session AFTER T1 is hit.

Entry gate (journal step 4), checked when an entry would fire; a blocked plan stays PENDING (one BLOCKED
event per reason) and may still enter later in its window. In order:
  weekly drawdown   this week's closed + open P&L <= -paper_weekly_dd_pct % of capital -> none till Monday
  loss streak       paper_streak_losses losing closes in a row -> none for paper_streak_pause sessions
  max open          paper_max_open positions already held
  entries per day   paper_max_entries_day entries already today (pending plans are tried best score_R first)
  open risk         (entry - stop) x qty of open positions + the new plan > paper_max_open_risk_pct % of capital
Backtest (Dec 2024-Nov 2026): trades started after a losing streak averaged -0.17R; a streak pause on top of
the pipeline's Bearish half size took total R from +44 to +89 (settings picked on that data: expect less).
The other limits cap concentration and loss; they are not expected to raise the average trade.
Every entry fill logs its slippage vs the plan entry in R (how much a chase costs).

Tracked WATCH plans (paper_watch_actions, default WATCH): plans the pipeline did not rate a buy are paper-traded
too, as strategy WL-watch-<list>-<after_t1>, at paper_watch_size_mult of the plan qty. They are measured exactly
like real plans but never pass through, use up or count toward the entry gate (open positions, entries per day,
open risk, loss streak, weekly drawdown). Real plans enter first each minute.

All orders are MARKET CNC orders sent when a level is crossed (the executor keeps the limit and
stop logic itself, so nothing is left resting in OpenAlgo). Every order checks Analyzer mode.
The two after-T1 rules not used by a plan run as shadows on the same prices (no orders).
"""
from __future__ import annotations

import csv
import logging
import math
import os
from datetime import date, datetime, time
from functools import lru_cache
from html import escape

from sqlalchemy.orm import Session

from .config import settings
from .models import ExternalFile, PaperEvent, PaperPlan
from .openalgo_client import NotPaperMode, OpenAlgo, OpenAlgoError
from .timeutil import now_ist

log = logging.getLogger("paper")

MODES = ("breakeven", "t1", "trail")
LIVE = ("PENDING", "OPEN", "T1_DONE")
HELD = ("OPEN", "T1_DONE")
MARKET_OPEN, MARKET_CLOSE, TIME_EXIT_AT = time(9, 15), time(15, 30), time(15, 20)
CONTEXT_KEYS = ["sector", "model_rank", "slot", "S_final", "conviction", "setup", "rr_t1", "rr_t2", "ev_R",
                "score_R", "p_sl", "p_t2", "global_score", "flows_score", "breadth_score", "gift_pct",
                "us_day_pct", "asia_day_pct", "size_mult", "hm_beta_1y", "x_global_link", "macro_note",
                "edge_p_t1", "be_p_t1", "price_regime"]
WATCH_PREFIX = "WL-watch-"        # strategy name of tracked WATCH plans (outside the entry gate)


def is_watch(p) -> bool:
    """A tracked WATCH plan: paper-traded to measure it, never counted by or limited by the entry gate."""
    return (p.strategy or "").startswith(WATCH_PREFIX)


def _edge(p) -> float:
    c = p.context or {}
    e = _num(c.get("edge_p_t1"))
    return e if e is not None else (_num(c.get("score_R")) or 0) - 1


# ------------------------------------------------------------------ helpers

def _num(v):
    try:
        f = float(v)
        return None if math.isnan(f) else f
    except (TypeError, ValueError):
        return None


_clock: datetime | None = None   # the executor's "now" while it runs (tests replay other days)


def clock() -> datetime:
    return _clock or now_ist()


def event(db: Session, plan_id: str, kind: str, message: str | None = None, **kw) -> None:
    db.add(PaperEvent(plan_id=plan_id, time=clock(), kind=kind, message=message, **kw))


def strategy_name(kind: str, lst: str, source: str, after_t1: str, watch: bool = False) -> str:
    if kind != "WL":
        return f"EXT-{source}"[:64]
    return f"{WATCH_PREFIX}{lst}-{after_t1}" if watch else f"WL-{lst}-{after_t1}"


@lru_cache(maxsize=4)
def _names(path: str, mtime: float) -> dict[str, str]:
    out = {}
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            r = {(k or "").strip().upper(): (v or "").strip() for k, v in r.items()}
            if r.get("SYMBOL"):
                out[r["SYMBOL"].upper()] = r.get("NAME OF COMPANY", "")
    return out


def company_names() -> dict[str, str]:
    """NSE symbol -> company name, from the pipeline's reference/EQUITY_L.csv (empty if not mounted)."""
    p = os.path.join(settings.watchlist_dir or "", "reference", "EQUITY_L.csv")
    if not settings.watchlist_dir or not os.path.exists(p):
        return {}
    return _names(p, os.path.getmtime(p))


def chase_cap(p: PaperPlan) -> float:
    if p.max_buy:
        return p.max_buy
    return p.entry + 0.25 * p.atr if p.atr else p.entry * 1.005


def risk_per_share(p: PaperPlan) -> float:
    base = p.entry_price or p.entry
    return max(base - p.sl, 1e-9)


def cost_R(p: PaperPlan) -> float:
    """Slippage both sides + charges, in R."""
    base = p.entry_price or p.entry
    return (2 * settings.slippage_bps / 1e4 * base + settings.round_trip_cost_pct / 100 * base) / risk_per_share(p)


def add_sessions(d: date, n: int) -> date:
    """d plus n weekdays (holidays not skipped: a pause can end one session early around a holiday)."""
    while n > 0:
        d = date.fromordinal(d.toordinal() + 1)
        n -= d.weekday() < 5
    return d


def market_minutes(a: datetime, b: datetime) -> int:
    """Market minutes (09:15-15:30, weekdays) between two times."""
    if not a or not b or b <= a:
        return 0
    total, d = 0, a.date()
    while d <= b.date():
        if d.weekday() < 5:
            lo = max(a, datetime.combine(d, MARKET_OPEN))
            hi = min(b, datetime.combine(d, MARKET_CLOSE))
            if hi > lo:
                total += int((hi - lo).total_seconds() // 60)
        d = date.fromordinal(d.toordinal() + 1)
    return total


# ------------------------------------------------------------------ the trade rule, shared by real + shadow

def new_state(open_qty: float, t1_part: float, sl: float) -> dict:
    return {"open": open_qty, "t1_part": t1_part, "t1_done": False, "sl": sl, "moved": False,
            "hi": None, "R": 0.0, "exit": None}


def step(st: dict, ltp: float, t1: float, t2: float, mode: str) -> list[tuple[float, str]]:
    """Advance one price. Returns the sells as (quantity, reason) and updates `st` in place
    (except `open` and `R`, which the caller books)."""
    if st["open"] <= 0 or st["exit"]:
        return []
    if not st["t1_done"]:
        if ltp <= st["sl"]:
            return [(st["open"], "sl")]
        if ltp >= t1:
            q = min(st["t1_part"], st["open"])
            st["t1_done"], st["hi"] = True, ltp
            sells = [(q, "t1")]
            if ltp >= t2 and st["open"] - q > 0:
                sells.append((st["open"] - q, "t2"))
            return sells
        return []
    st["hi"] = max(st["hi"] or ltp, ltp)
    if ltp >= t2:
        return [(st["open"], "t2")]
    if ltp <= st["sl"]:
        return [(st["open"], f"{mode}_stop" if st["moved"] else "sl")]
    return []


def protective_level(mode: str, entry: float, t1: float, hi: float | None, atr: float | None) -> float:
    if mode == "t1":
        return t1
    if mode == "trail" and atr and hi:
        return max(entry, hi - settings.paper_trail_atr * atr)
    return entry


def _shadow_book(st: dict, sells, entry: float, risk: float, ltp: float):
    for q, reason in sells:
        st["R"] += q * (ltp - entry) / risk
        st["open"] -= q
        if st["open"] <= 1e-9:
            st["open"], st["exit"] = 0.0, reason


# ------------------------------------------------------------------ loading the watchlist

def latest_plan_file(today: date) -> tuple[date, str] | None:
    """Newest <run_date>/trade_plan.csv with run_date before today."""
    root = settings.watchlist_dir
    if not root or not os.path.isdir(root):
        return None
    best = None
    for name in os.listdir(root):
        try:
            d = date.fromisoformat(name)
        except ValueError:
            continue
        p = os.path.join(root, name, "trade_plan.csv")
        if d < today and os.path.exists(p) and (best is None or d > best[0]):
            best = (d, p)
    return best


def plan_ready(today: date) -> bool:
    """The VM's pipeline timer touches state/plan_ready_<today> when the run succeeded.
    Without the timer (local runs), a trade_plan.csv written today counts as ready."""
    if os.path.exists(os.path.join(settings.state_dir, f"plan_ready_{today:%Y-%m-%d}")):
        return True
    f = latest_plan_file(today)
    return bool(f) and datetime.fromtimestamp(os.path.getmtime(f[1])).date() == today


def load_watchlist(db: Session, today: date | None = None) -> dict:
    """Turn the newest trade_plan.csv into PENDING plans. Idempotent (plan_id is unique)."""
    today = today or now_ist().date()
    f = latest_plan_file(today)
    if not f:
        return {"run_date": None, "loaded": 0, "skipped": []}
    run_date, path = f
    take = {a.strip() for a in settings.paper_take_actions.split(",") if a.strip()}
    watch = {a.strip() for a in settings.paper_watch_actions.split(",") if a.strip()} - take
    names = company_names()
    loaded, skipped = 0, []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    live = db.query(PaperPlan).filter(PaperPlan.kind == "WL", PaperPlan.status.in_(LIVE)).all()
    open_syms = {(p.symbol, is_watch(p)) for p in live}   # one live plan per symbol in each group
    for r in rows:
        sym, lst = (r.get("symbol") or "").strip().upper(), (r.get("list") or "").strip() or "top15"
        act = (r.get("macro_action") or "").strip()
        if act not in take and act not in watch:
            continue
        tracked = act in watch
        pid = f"WL:{run_date}:{sym}:{lst}"
        if db.get(PaperPlan, pid):
            continue
        entry, sl, t1, t2 = (_num(r.get(k)) for k in ("entry", "sl", "t1", "t2"))
        qty = int(_num(r.get("final_qty")) or 0)
        if tracked and qty >= 1:
            qty = max(1, int(qty * settings.paper_watch_size_mult))
        if not (sym and entry and sl and t1 and t2 and qty >= 1 and sl < entry < t1 < t2):
            skipped.append(f"{sym}: incomplete levels or qty")
            continue
        if (sym, tracked) in open_syms:
            skipped.append(f"{sym}: already has an open {'WATCH ' if tracked else ''}paper plan")
            continue
        order = (r.get("order") or "LIMIT").strip().upper()
        after = (r.get("after_t1") or "breakeven").strip()
        db.add(PaperPlan(
            plan_id=pid, kind="WL", source="pipeline", list=lst, strategy=strategy_name("WL", lst, "", after, tracked),
            run_date=run_date, created_at=now_ist(), symbol=sym, name=r.get("name") or names.get(sym),
            exchange=settings.openalgo_exchange, order_type=order, close=_num(r.get("close")), entry=entry,
            max_buy=_num(r.get("max_buy")), sl=sl, t1=t1, t2=t2, atr=_num(r.get("atr")), qty=qty,
            qty_t1=max(1, min(qty, math.ceil(qty / 2) if tracked else
                              int(_num(r.get("final_qty_t1")) or math.ceil(qty / 2)))),
            after_t1=after if after in MODES else "breakeven", p_t1=_num(r.get("p_t1")),
            exp_days_t1=_num(r.get("exp_days_t1")), regime=r.get("regime") or None, M=_num(r.get("M")),
            light=r.get("light") or None, macro_action=r.get("macro_action"),
            entry_window=1 if order == "MARKET" else settings.paper_entry_window,
            context={k: r.get(k) for k in CONTEXT_KEYS if r.get(k) not in (None, "")},
            status="PENDING", current_sl=sl, updated_at=now_ist()))
        event(db, pid, "LOADED", f"{'WATCH (tracked) ' if tracked else ''}{order} entry {entry} sl {sl} t1 {t1} "
                                 f"t2 {t2} qty {qty}")
        open_syms.add((sym, tracked))
        loaded += 1
    db.commit()
    return {"run_date": run_date.isoformat(), "loaded": loaded, "skipped": skipped}


# ------------------------------------------------------------------ Telegram text

def _lv(v) -> str:
    return "–" if v is None else f"{v:,.2f}"


def plan_line(p: PaperPlan) -> str:
    name = f" · {escape(p.name)}" if p.name else ""
    cap = f" (max {_lv(p.max_buy)})" if p.max_buy else ""
    pt = f" · P(T1) {p.p_t1:.0%}" if p.p_t1 is not None else ""
    dd = f" ~{p.exp_days_t1:.0f}d" if p.exp_days_t1 is not None else ""
    # a LIMIT / BUY-STOP plan starts only if the price first moves to the entry: say so, next to the last close,
    # so a T1 near today's price is not read as "already reached"
    cond = ""
    if p.close and p.order_type == "LIMIT":
        cond = f"\n   only if it dips to {_lv(p.entry)} (last close {_lv(p.close)})"
    elif p.close and p.order_type == "BUY-STOP":
        cond = f"\n   only if it rises to {_lv(p.entry)} (last close {_lv(p.close)})"
    return (f"<b>{escape(p.symbol)}</b>{name} [{escape(p.list)}]\n"
            f"   {p.order_type} {_lv(p.entry)}{cap} · SL {_lv(p.sl)} · T1 {_lv(p.t1)} · T2 {_lv(p.t2)} · "
            f"qty {p.qty} ({p.qty_t1} at T1){pt}{dd}{cond}")


def calls_message(db: Session, today: date | None = None) -> str:
    today = today or now_ist().date()
    pend = db.query(PaperPlan).filter(PaperPlan.status == "PENDING").order_by(PaperPlan.kind.desc(),
                                                                               PaperPlan.symbol).all()
    new_wl = [p for p in pend if p.kind == "WL" and p.sessions_waiting == 0 and not is_watch(p)]
    new_watch = [p for p in pend if p.kind == "WL" and p.sessions_waiting == 0 and is_watch(p)]
    ext = [p for p in pend if p.kind == "EXT"]
    old_wl = [p for p in pend if p.kind == "WL" and p.sessions_waiting > 0]
    held = db.query(PaperPlan).filter(PaperPlan.status.in_(HELD)).order_by(PaperPlan.symbol).all()
    waiting = db.query(ExternalFile).filter(ExternalFile.status == "AWAITING").count()
    ref = new_wl[0] if new_wl else None
    head = f"📋 <b>Today's paper calls · {today:%a %d %b}</b>"
    if ref and ref.light:
        head += f"\nMarket {escape(ref.light)} · regime {escape(ref.regime or '–')} · M {_lv(ref.M)}"
    lines = [head, ""]
    lines.append(f"<b>Watchlist ({len(new_wl)} new)</b>" if new_wl else "Watchlist: no new calls today.")
    lines += [plan_line(p) for p in new_wl]
    if new_watch:
        lines += ["", f"<b>WATCH, tracked only ({len(new_watch)})</b> · paper-traded to measure them, outside the limits"]
        lines += [f"• {escape(p.symbol)} {p.order_type} {_lv(p.entry)} · SL {_lv(p.sl)} · T1 {_lv(p.t1)} · qty {p.qty}"
                  for p in new_watch]
    if old_wl:
        lines += ["", f"<b>Still waiting for entry ({len(old_wl)})</b>"]
        lines += [f"• {escape(p.symbol)}{' (WATCH)' if is_watch(p) else ''} {p.order_type} {_lv(p.entry)} · "
                  f"day {p.sessions_waiting + 1}/{p.entry_window}"
                  for p in old_wl]
    if ext:
        lines += ["", f"<b>External, approved ({len(ext)})</b>"] + [plan_line(p) + f" · {escape(p.source)}" for p in ext]
    if held:
        lines += ["", f"<b>Open positions ({len(held)})</b>"]
        lines += [f"• {escape(p.symbol)} [{escape(p.strategy)}] in {_lv(p.entry_price)} · stop {_lv(p.current_sl)}"
                  f"{' · T1 done' if p.status == 'T1_DONE' else ''} · day {p.sessions_held}" for p in held]
    if waiting:
        lines += ["", f"⏳ {waiting} external file(s) waiting for your approval (/external)"]
    lines += ["", "Orders start at 09:15. Paper trades only (OpenAlgo Analyzer mode)."]
    return "\n".join(lines)


# ------------------------------------------------------------------ executor

class Executor:
    def __init__(self, db: Session, client: OpenAlgo, now: datetime | None = None):
        self.db, self.oa, self.now = db, client, now or now_ist()
        self.blocked: str | None = None   # set when an order was refused (not paper mode)
        self._acct: dict | None = None    # account state for the entry gate, built once per tick

    # --- entry gate (journal step 4)
    def _account(self) -> dict:
        if self._acct is None:
            today = self.now.date()
            monday = date.fromordinal(today.toordinal() - today.weekday())
            real = PaperPlan.strategy.notlike(WATCH_PREFIX + "%")          # tracked WATCH plans don't count
            held = self.db.query(PaperPlan).filter(PaperPlan.status.in_(HELD), real).all()
            closed = (self.db.query(PaperPlan).filter(PaperPlan.status == "CLOSED", PaperPlan.exit_time.isnot(None),
                                                      real).order_by(PaperPlan.exit_time).all())
            streak, pause_until = 0, None
            for c in closed:                       # same walk as the backtest: reset after each pause
                r = plan_result(c)["R_net"]
                if r is None:
                    continue
                streak = streak + 1 if r < 0 else 0
                if settings.paper_streak_losses and streak >= settings.paper_streak_losses:
                    pause_until, streak = add_sessions(c.exit_time.date(), settings.paper_streak_pause), 0
            week = sum(plan_result(c)["realised"] or 0 for c in closed if c.exit_time.date() >= monday)
            for h in held:
                res = plan_result(h)
                week += (res["realised"] or 0) + (res["unrealised"] or 0)
            self._acct = {
                "open": len(held),
                "risk": sum(h.open_qty * max((h.entry_price or h.entry) - (h.current_sl or h.sl), 0) for h in held),
                "entries": self.db.query(PaperPlan).filter(PaperPlan.entry_time >= datetime.combine(today, time(0)),
                                                           real).count(),
                "pause_until": pause_until, "week_pnl": week, "monday": monday}
        return self._acct

    def _gate(self, p: PaperPlan) -> str | None:
        """Why this entry may not fire now, or None."""
        if not settings.paper_gate or is_watch(p):
            return None
        a, cap, today = self._account(), settings.paper_capital, self.now.date()
        if settings.paper_weekly_dd_pct and a["week_pnl"] <= -settings.paper_weekly_dd_pct / 100 * cap:
            return f"weekly drawdown {a['week_pnl']:,.0f} (limit -{settings.paper_weekly_dd_pct:g}%): none till Monday"
        if a["pause_until"] and today <= a["pause_until"]:
            return (f"{settings.paper_streak_losses} losses in a row: paused through {a['pause_until']}")
        if settings.paper_max_open and a["open"] >= settings.paper_max_open:
            return f"{a['open']} positions open (max {settings.paper_max_open})"
        if settings.paper_max_entries_day and a["entries"] >= settings.paper_max_entries_day:
            return f"{a['entries']} entries today (max {settings.paper_max_entries_day})"
        new = p.qty * max(p.entry - p.sl, 0)
        if settings.paper_max_open_risk_pct and a["risk"] + new > settings.paper_max_open_risk_pct / 100 * cap:
            return (f"open risk {a['risk'] + new:,.0f} with this plan > {settings.paper_max_open_risk_pct:g}% "
                    f"of {cap:,.0f}")
        return None

    def _order(self, p: PaperPlan, side: str, qty: int, ltp: float, reason: str) -> float | None:
        """Send a MARKET order, return the fill price (order status average, else LTP), None on failure."""
        if self.blocked:
            return None
        try:
            oid = self.oa.place_market(p.symbol, side, qty, p.strategy, p.exchange)
        except NotPaperMode as e:
            self.blocked = str(e)
            event(self.db, p.plan_id, "ERROR", f"order NOT sent: {e}", side=side, qty=qty, ltp=ltp)
            return None
        except OpenAlgoError as e:
            event(self.db, p.plan_id, "ERROR", f"{side} {qty} failed: {e}", side=side, qty=qty, ltp=ltp)
            return None
        price = ltp
        try:
            st = self.oa.order_status(oid, p.strategy)
            avg = _num(st.get("average_price") or st.get("price"))
            if avg and avg > 0:
                price = avg
        except OpenAlgoError:
            pass
        p.order_ids = (p.order_ids or []) + [oid]
        event(self.db, p.plan_id, "FILL", reason, side=side, qty=qty, price=price, ltp=ltp, order_id=oid)
        return price

    # --- entries
    def _entry_trigger(self, p: PaperPlan, ltp: float) -> bool:
        if p.order_type == "LIMIT":
            return ltp <= p.entry
        if p.order_type == "BUY-STOP":
            return p.entry <= ltp <= chase_cap(p)
        return ltp <= chase_cap(p)

    def _try_entry(self, p: PaperPlan, ltp: float):
        if p.kind == "WL" and p.run_date >= self.now.date():
            return                                     # a plan starts the session after its run date
        if not self._entry_trigger(p, ltp):
            return
        if ltp <= p.sl:
            p.status, p.status_reason = "CANCELLED", f"price {ltp} at/below SL before entry"
            event(self.db, p.plan_id, "CANCELLED", p.status_reason, ltp=ltp)
            return
        why = self._gate(p)
        if why:
            if p.status_reason != f"blocked: {why}":       # one event per reason, not one per minute
                p.status_reason = f"blocked: {why}"
                event(self.db, p.plan_id, "BLOCKED", why, ltp=ltp)
            return
        slip = (ltp - p.entry) / max(p.entry - p.sl, 1e-9)
        price = self._order(p, "BUY", p.qty, ltp, f"entry ({p.order_type}), {slip:+.2f}R vs plan entry")
        if price is None:
            return
        if not is_watch(p):
            a = self._account()
            a["open"], a["entries"] = a["open"] + 1, a["entries"] + 1
            a["risk"] += p.qty * max(price - p.sl, 0)
        p.status, p.status_reason, p.entry_price, p.entry_time = "OPEN", None, price, self.now
        p.filled_qty = p.open_qty = p.qty
        p.current_sl, p.high_since_entry, p.low_since_entry, p.first_hit = p.sl, price, price, "none"
        f1 = p.qty_t1 / p.qty if p.qty else 1.0
        p.shadow = {m: new_state(1.0, f1, p.sl) for m in MODES}

    # --- exits
    def _manage(self, p: PaperPlan, ltp: float):
        p.high_since_entry = max(p.high_since_entry or ltp, ltp)
        p.low_since_entry = min(p.low_since_entry or ltp, ltp)
        risk = risk_per_share(p)
        # shadows (fractions of the position, all three rules)
        sh = dict(p.shadow or {})
        for m in MODES:
            st = dict(sh.get(m) or new_state(1.0, p.qty_t1 / p.qty, p.sl))
            _shadow_book(st, step(st, ltp, p.t1, p.t2, m), p.entry_price, risk, ltp)
            sh[m] = st
        p.shadow = sh
        # real position
        st = {"open": p.open_qty, "t1_part": p.qty_t1, "t1_done": p.status == "T1_DONE",
              "sl": p.current_sl, "moved": (p.current_sl or 0) > p.sl + 1e-9, "hi": p.high_since_t1,
              "R": 0.0, "exit": None}
        for q, reason in step(st, ltp, p.t1, p.t2, p.after_t1):
            q = int(round(q))
            if q <= 0:
                continue
            price = self._order(p, "SELL", q, ltp, reason)
            if price is None:
                return
            if reason == "t1":
                p.status, p.t1_time, p.t1_session = "T1_DONE", self.now, p.sessions_held
                p.first_hit = p.first_hit if p.first_hit not in (None, "none") else "t1"
                event(self.db, p.plan_id, "T1", f"T1 {p.t1} hit; stop moves to {p.after_t1} from next session", ltp=ltp)
            if reason == "sl" and p.first_hit in (None, "none"):
                p.first_hit = "sl"
            if reason == "t2":
                p.t2_time = self.now
            p.open_qty -= q
            p.exit_qty += q
            p.exit_value += q * price
            if p.open_qty <= 0:
                p.open_qty, p.status, p.exit_time, p.exit_reason = 0, "CLOSED", self.now, reason
                event(self.db, p.plan_id, "EXIT", f"closed: {reason}", ltp=ltp)
                return
        p.high_since_t1 = st["hi"] if p.status == "T1_DONE" else p.high_since_t1

    def _time_exit(self, p: PaperPlan, ltp: float):
        price = self._order(p, "SELL", p.open_qty, ltp, "time")
        if price is None:
            return
        p.exit_qty += p.open_qty
        p.exit_value += p.open_qty * price
        p.open_qty, p.status, p.exit_time, p.exit_reason = 0, "CLOSED", self.now, "time"
        event(self.db, p.plan_id, "EXIT", f"time exit after {p.sessions_held} sessions", ltp=ltp)
        risk = risk_per_share(p)
        for m, st in (p.shadow or {}).items():
            st = dict(st)
            if not st.get("exit") and st["open"] > 0:
                _shadow_book(st, [(st["open"], "time")], p.entry_price, risk, ltp)
            p.shadow = {**p.shadow, m: st}

    def tick(self) -> dict:
        global _clock
        _clock = self.now
        try:
            return self._tick()
        finally:
            _clock = None

    def _tick(self) -> dict:
        t = self.now.time()
        if not (MARKET_OPEN <= t < MARKET_CLOSE):
            return {"skipped": "market closed"}
        plans = self.db.query(PaperPlan).filter(PaperPlan.status.in_(LIVE)).all()
        if not plans:
            return {"plans": 0}
        ltps = self.oa.quotes(sorted({p.symbol for p in plans}))
        done = 0
        # held positions first (exits free risk), then pending entries: real plans before tracked WATCH, best edge
        # over break-even first (the daily cap and the open-risk limit then keep the best plans)
        plans.sort(key=lambda p: (p.status == "PENDING", is_watch(p), -_edge(p)))
        for p in plans:
            ltp = ltps.get(p.symbol)
            if ltp is None:
                continue
            p.last_ltp = ltp
            if p.status == "PENDING":
                self._try_entry(p, ltp)
            if p.status in HELD:
                self._manage(p, ltp)
            if p.status in HELD and t >= TIME_EXIT_AT and p.sessions_held >= settings.paper_max_hold:
                self._time_exit(p, ltp)
            p.updated_at = self.now
            done += 1
        self.db.commit()
        return {"plans": len(plans), "priced": done, "blocked": self.blocked}


def end_of_day(db: Session, today: date | None = None) -> dict:
    """Once per trading day after the close: count sessions, expire stale orders/approvals,
    set tomorrow's stop by each after-T1 rule (real + shadows)."""
    global _clock
    today = today or now_ist().date()
    _clock = datetime.combine(today, time(15, 40))
    try:
        return _end_of_day(db, today)
    finally:
        _clock = None


def _end_of_day(db: Session, today: date) -> dict:
    counts = {"expired": 0, "stops_moved": 0}
    for p in db.query(PaperPlan).filter(PaperPlan.status.in_(LIVE)).all():
        if p.status == "PENDING":
            if p.kind == "WL" and p.run_date >= today:
                continue
            p.sessions_waiting += 1
            if p.sessions_waiting >= p.entry_window:
                why = (p.status_reason or "")
                why = f"expired while {why}" if why.startswith("blocked") else "entry not reached in time"
                p.status, p.status_reason, p.first_hit = "EXPIRED", why[:200], "none"
                p.updated_at = clock()
                event(db, p.plan_id, "EXPIRED", p.status_reason)
                counts["expired"] += 1
            continue
        p.sessions_held += 1
        p.updated_at = clock()
        if p.status == "T1_DONE":
            lvl = protective_level(p.after_t1, p.entry_price, p.t1, p.high_since_t1, p.atr)
            if lvl > (p.current_sl or 0) + 1e-9:
                p.current_sl = lvl
                event(db, p.plan_id, "SL_MOVE", f"stop -> {lvl:.2f} ({p.after_t1}) from next session")
                counts["stops_moved"] += 1
        sh = dict(p.shadow or {})
        for m, st in sh.items():
            st = dict(st)
            if st.get("t1_done") and not st.get("exit"):
                st["sl"] = max(st["sl"], protective_level(m, p.entry_price, p.t1, st.get("hi"), p.atr))
                st["moved"] = True
            sh[m] = st
        p.shadow = sh
    for f in db.query(ExternalFile).filter(ExternalFile.status == "AWAITING").all():
        f.sessions_waiting += 1
        if f.sessions_waiting >= f.valid_days:
            f.status, f.decided_at = "EXPIRED", clock()
            for p in db.query(PaperPlan).filter(PaperPlan.external_file_id == f.id,
                                                PaperPlan.status == "AWAITING_APPROVAL").all():
                p.status, p.status_reason = "EXPIRED", "not approved in time"
                event(db, p.plan_id, "EXPIRED", p.status_reason)
            counts["expired"] += 1
    db.commit()
    return counts


# ------------------------------------------------------------------ results per plan

def plan_result(p: PaperPlan) -> dict:
    """Ledger numbers for one plan, with slippage and charges."""
    b = settings.slippage_bps / 1e4
    out = {"realised": None, "unrealised": None, "R_net": None, "mfe_R": None, "mae_R": None}
    if not p.entry_price or not p.filled_qty:
        return out
    risk = risk_per_share(p)
    buy = p.entry_price * (1 + b)
    sold = p.exit_value * (1 - b) - p.exit_qty * buy
    charges = settings.round_trip_cost_pct / 100 * p.entry_price * p.exit_qty
    out["realised"] = round(sold - charges, 2)
    if p.open_qty and p.last_ltp:
        out["unrealised"] = round(p.open_qty * (p.last_ltp * (1 - b) - buy), 2)
    if p.status == "CLOSED":
        out["R_net"] = round(out["realised"] / (risk * p.filled_qty), 3)
    out["mfe_R"] = round((p.high_since_entry - p.entry_price) / risk, 3) if p.high_since_entry else None
    out["mae_R"] = round((p.low_since_entry - p.entry_price) / risk, 3) if p.low_since_entry else None
    return out


def shadow_R(p: PaperPlan) -> dict:
    c = cost_R(p) if p.entry_price else 0
    out = {}
    for m in MODES:
        st = (p.shadow or {}).get(m)
        out[m] = round(st["R"] - c, 3) if st and st.get("exit") else None
    return out
