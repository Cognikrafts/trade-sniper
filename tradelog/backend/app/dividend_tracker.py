"""Dividend picks: the Telegram message, and a track record of every stock it put on the ACCUMULATE list.

The pipeline's dividend step writes <watchlist>/dividend/recommendation.json: today's list, the message (when one is
due) and, for each earlier pick, its close plus every dividend, split and bonus. The recommendation part of a row is
frozen when the message goes out. The result is worked out again from scratch on each new file, so late corrections
in the feed are picked up.

The shortlist has its own record, kept from every day's file whether or not a message is sent: when a stock joined and at
what price, when and why it left, and its result since it joined.
"""
import json
import os
import statistics
from datetime import date, datetime, timedelta
from html import escape

from sqlalchemy.orm import Session

from .config import settings
from .models import DividendRecommendation as Rec, DividendShortlist as Short

BUY = ("ACCUMULATE", "STRONG")           # sound, good value and near its 52-week low; or high priority but not near it
OFF = "OFF LIST"              # no longer passes the dividend screen; `why` says what happened
NEW_AFTER = 90                # days off the list before a return counts as a new recommendation
SEND_WITHIN = timedelta(days=3)   # an unsent message is retried this long, then it is old news
DETAILS = ("yield_ttm_pct", "yield_median_5y_pct", "dps_safe", "dps_cagr_5y_pct", "years_paid", "fcf_cover_3y",
           "debt_equity", "return_5y_pct", "pe", "pe_median_5y", "months", "why", "low_52w", "above_low_pct", "accumulate_below", "plan", "fd_note",
           "priority", "f_fundamentals", "f_fd", "f_valuation", "f_market", "vs_nifty_6m", "fd_price_growth_pct")


def load() -> dict | None:
    try:
        with open(os.path.join(settings.watchlist_dir, "dividend", "recommendation.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _day(v) -> date | None:
    return date.fromisoformat(v) if v else None


def is_due(data: dict | None, now: datetime) -> bool:
    if not data or not data.get("due") or not data.get("message"):
        return False
    made = datetime.fromisoformat(data["generated"]).replace(tzinfo=None)
    return now - made <= SEND_WITHIN


# ------------------------------------------------------------------ recommendations

def save(db: Session, data: dict, sent_at: datetime):
    """One row per stock the message put on the list. A stock already being tracked keeps its first row."""
    day = _day(data["date"])
    bench = (data["track"].get(data["benchmark"]) or {}).get("close")
    latest = {}
    for r in db.query(Rec).order_by(Rec.price_date):
        latest[r.symbol] = r
    for p in data["picks"]:
        old = latest.get(p["symbol"])
        if p["signal"] not in BUY or (old and (day - old.last_in_zone).days < NEW_AFTER):
            continue
        db.add(Rec(key=f"{p['symbol']}:{day}", symbol=p["symbol"], name=p.get("name"), industry=p.get("industry"),
                   sent_at=sent_at, price_date=day, price=p["close"], buy_below=p.get("buy_below"), score=p.get("score"),
                   yield_pct=p.get("yield_safe_pct"), payout_pct=p.get("payout_3y_pct"),
                   details={**{k: p.get(k) for k in DETAILS}, "list": p["signal"], "shortlist": p.get("shortlist")}, bench_price=bench,
                   signal=p["signal"], last_in_zone=day, last_price=p["close"], last_date=day, bench_last=bench,
                   units=1.0, dividends=0.0, payments=[]))
    db.commit()


def update(db: Session, data: dict | None):
    """Today's signal, price and dividends for every tracked stock."""
    if not data:
        return
    day, picks = _day(data["date"]), {p["symbol"]: p for p in data["picks"]}
    bench = data["track"].get(data["benchmark"]) or {}
    for r in db.query(Rec).all():
        if day < r.last_date:                       # an older file (a rerun by hand) must not turn the clock back
            continue
        p, t = picks.get(r.symbol), data["track"].get(r.symbol)
        if p:
            r.signal, r.why = p["signal"], p.get("why")
            r.buy_below_now, r.next_ex, r.next_ex_announced = p.get("buy_below"), _day(p.get("next_ex")), p["next_ex_announced"]
            if p.get("plan") and p["plan"]["start"] == ((r.details or {}).get("plan") or {}).get("start"):
                r.details = {**r.details, "plan": p["plan"]}      # which parts were reached; prices change only with a split
            if p["signal"] in BUY and (day - r.last_in_zone).days < NEW_AFTER:      # after longer, save() opens a new row
                r.last_in_zone = day
        elif t and t.get("off"):
            r.signal, r.why = OFF, t["off"]
            r.next_ex, r.next_ex_announced, r.buy_below_now = None, None, None
        # otherwise the pipeline had no data for it today: keep yesterday's view
        _measure(r, t, bench, day)
    _update_shortlist(db, data, day, picks, bench)
    db.commit()


def _measure(r, t: dict | None, bench: dict, day: date):
    """The result of a row since its price_date. Not traded today: the last one stays."""
    if not t:
        return
    r.last_price, r.last_date = t["close"], day
    r.units, r.dividends, r.payments, r.check = _follow(t["actions"], r.price_date, day)
    if bench.get("close"):
        r.bench_last = bench["close"] * _follow(bench["actions"], r.price_date, day)[0]


def _update_shortlist(db: Session, data: dict, day: date, picks: dict, bench: dict):
    """Joins, exits and results of the shortlist. Back within NEW_AFTER days = the same stay goes on; later = a new one."""
    rows = db.query(Short).order_by(Short.price_date).all()
    if any(day < r.last_date for r in rows):        # an older file
        return
    latest = {r.symbol: r for r in rows}
    for sym, r in latest.items():
        p, t = picks.get(sym), data["track"].get(sym) or {}
        if r.left_date or (p and p.get("shortlist")) or not (p or t.get("off")):      # no data today is not an exit
            continue
        if r.price_date == day:                     # the day's file was made again and it is no longer on the list
            db.delete(r)
            rows.remove(r)
            continue
        r.left_date, r.left_why = day, _why_left(p, t)
    for sym, p in picks.items():
        if not p.get("shortlist"):
            continue
        r = latest.get(sym)
        if r and (not r.left_date or (day - r.left_date).days < NEW_AFTER):
            r.kind, r.left_date, r.left_why = p["shortlist"], None, None
            continue
        r = Short(key=f"{sym}:{day}", symbol=sym, name=p.get("name"), industry=p.get("industry"), kind=p["shortlist"], price_date=day,
                  price=p["close"], priority=p.get("priority"), bench_price=bench.get("close"), last_price=p["close"], last_date=day,
                  units=1.0, dividends=0.0, payments=[], bench_last=bench.get("close"))
        db.add(r)
        rows.append(r)
    for r in rows:
        _measure(r, data["track"].get(r.symbol), bench, day)


def _why_left(p: dict | None, t: dict) -> str:
    if not p:
        return t["off"]
    if p["signal"] not in BUY:
        return f"now {p['signal']}: {p.get('why') or 'no longer on a buy list'}"
    return p.get("shortlist_why") or (f"priority fell to {p['priority']:.0f}" if p.get("priority") is not None else "no longer passes")


def _follow(actions: list[dict], start: date, end: date):
    """One share held from `start`: (shares now, rupees of dividends received, payments, warning)."""
    units, cash, payments, warning = 1.0, 0.0, [], None
    for a in sorted(actions, key=lambda a: (a["ex"], "dividend" not in a)):      # same day: the dividend is on the old shares
        if not start < _day(a["ex"]) <= end:
            continue
        if a.get("factor"):
            units /= a["factor"]
        elif a.get("dividend"):
            cash += units * a["dividend"]
            payments.append({"ex": a["ex"], "amount": a["dividend"], "per_first_share": round(units * a["dividend"], 4)})
        elif "dividend" in a:
            warning = f"The dividend of {a['ex']} has no amount yet: the return is too low until it does."
        elif a.get("event"):
            warning = f"{a['event'].capitalize()} on {a['ex']}: the return shown leaves out its value."
    return units, round(cash, 4), payments, warning


# ------------------------------------------------------------------ results

def result(r: Rec | Short) -> dict:
    """Returns in % of the recommended price. Benchmark: the Nifty ETF over the same days (it reinvests dividends)."""
    price = 100 * (r.last_price * r.units / r.price - 1)
    income = 100 * r.dividends / r.price
    bench = 100 * (r.bench_last / r.bench_price - 1) if r.bench_last and r.bench_price else None
    return {"days": (r.last_date - r.price_date).days, "price_pct": price, "income_pct": income, "total_pct": price + income,
            "bench_pct": bench, "ahead_pct": price + income - bench if bench is not None else None}


def needs_review(r: Rec) -> bool:
    """It fails a check now, or missed a dividend: the reasons to think again about a long-term holding."""
    return r.signal == "REJECT" or (r.signal == OFF and "missed" in (r.why or ""))


def as_dict(r: Rec | Short) -> dict:
    out = {c.name: getattr(r, c.name) for c in r.__table__.columns}
    out = {k: v.isoformat() if isinstance(v, (date, datetime)) else v for k, v in out.items()}
    return {**out, **result(r)}


def summary(rows: list) -> dict:
    done = [x for x in map(result, rows) if x["days"] > 0]
    mid = lambda k: statistics.median(v) if (v := [x[k] for x in done if x[k] is not None]) else None
    ahead = [x["ahead_pct"] > 0 for x in done if x["ahead_pct"] is not None]
    return {"count": len(rows), "measured": len(done), "median_total": mid("total_pct"), "median_income": mid("income_pct"),
            "median_bench": mid("bench_pct"), "median_ahead": mid("ahead_pct"), "ahead_rate": sum(ahead) / len(ahead) if ahead else None}


def stats(rows: list[Rec]) -> dict:
    return {**summary(rows), "review": sum(map(needs_review, rows)), "since": min(r.sent_at for r in rows).date().isoformat() if rows else None}


def overview(db: Session) -> dict:
    data = load() or {}
    rows = db.query(Rec).order_by(Rec.price_date.desc(), Rec.score.desc(), Rec.symbol).all()
    short = db.query(Short).order_by(Short.left_date.isnot(None), Short.price_date.desc(), Short.priority.desc(), Short.symbol).all()
    # "Other picks" are the ones not on the shortlist when they were sent. A stock that joins it later stays in both groups:
    # taking the later winners out of the others would flatter the shortlist.
    others = [r for r in rows if not (r.details or {}).get("shortlist")]
    return {"items": [{**as_dict(r), "review": needs_review(r)} for r in rows], "stats": stats(rows),
            "shortlist": [as_dict(r) for r in short], "compare": {"shortlist": summary(short), "others": summary(others)}, "date": data.get("date"),
            "picks": data.get("picks", []), "basket": data.get("basket"), "missing": data.get("missing", []), "market": data.get("market"),
            "priority": data.get("priority")}


# ------------------------------------------------------------------ message

def message(db: Session | None, data: dict) -> str:
    """The pipeline's message, plus how the earlier picks are doing. Telegram gets HTML, so the text is escaped."""
    text = escape(data["message"], quote=False)
    if db is None:
        return text
    rows, extra = db.query(Rec).all(), []
    s = stats(rows)
    if s["measured"]:
        bench = f"; Nifty 50 {s['median_bench']:+.1f}% over the same days" if s["median_bench"] is not None else ""
        extra.append(f"📈 Track record: {s['measured']} earlier picks since {date.fromisoformat(s['since']):%d %b %Y}, "
                     f"median {s['median_total']:+.1f}% with dividends{bench}.")
    bad = [r for r in rows if needs_review(r)]
    if bad:
        extra.append("⚠️ Earlier picks to look at again:")
        extra += [f"• {escape(r.symbol)}: {escape(r.why or r.signal, quote=False)}" for r in bad[:8]]
        extra += [f"…and {len(bad) - 8} more in the Dividends tab"] if len(bad) > 8 else []
    return text + ("\n\n" + "\n".join(extra) if extra else "")
