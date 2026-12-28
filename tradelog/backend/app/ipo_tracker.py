"""Track record of the IPO messages: what was recommended, the figures at that moment, and how the listing went.

The recommendation part of a row is frozen once the Telegram message is out. Listing results come later from the
pipeline's <watchlist>/ipo/listings.json.
"""
import json
import os
import re
import statistics
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .config import settings
from .models import IpoRecommendation

BUY = ("APPLY", "CONSIDER")
VERDICTS = ("APPLY", "CONSIDER", "WAIT", "SKIP")
SIGNALS = ("strong", "moderate", "weak")
KINDS = {"IPO": "Mainboard", "SME": "SME"}


def lots(ipo_type: str | None) -> int:
    """Lots in the smallest application."""
    return 2 if ipo_type == "SME" else 1


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _day(v) -> date | None:
    return date.fromisoformat(v) if v else None


def _fill(row: IpoRecommendation, i: dict, final: bool):
    """Copy one IPO of the pipeline's recommendation.json into a row."""
    grade, passed, known = i.get("quality") or (None, None, None)
    price, lot = i.get("price"), i.get("lot")
    row.source_id = i.get("id")
    row.name, row.type, row.verdict = i["name"], i.get("type"), i["verdict"]
    row.final_figures, row.notes = final, i.get("notes") or []
    row.issue_price, row.lot = price, lot
    row.min_shares = int(lot * lots(i.get("type"))) if lot else None
    row.open_date, row.close_date, row.listing_date = _day(i.get("open")), _day(i["close"]), _day(i.get("listing"))
    row.gmp_pct, row.gmp_rs = i.get("gmp_pct"), i.get("gmp_rs")
    row.qib, row.nii, row.retail, row.total_sub = (i.get(k) for k in ("qib", "nii", "retail", "total_sub"))
    row.qib_signal = i.get("qib_signal")
    row.quality, row.quality_passed, row.quality_known = grade, passed, known
    row.details = i.get("details")


def save(db: Session, ipos: list[dict], final: bool, now: datetime, sent: bool):
    """Store the message's IPOs. Called before sending (a failed send can be refreshed) and again once it is sent."""
    for i in ipos:
        key = f"IG:{i['id']}" if i.get("id") else f"{_slug(i['name'])[:60]}:{i['close']}"
        row = db.get(IpoRecommendation, key)
        if row and row.sent_at:
            continue
        if not row:
            row = IpoRecommendation(key=key)
            db.add(row)
        _fill(row, i, final)
        row.sent_at = now if sent else None
    db.commit()


def _read(name: str) -> dict:
    try:
        with open(os.path.join(settings.watchlist_dir, "ipo", name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def update_results(db: Session, now: datetime):
    """Fill in listing results. Rows stay open for corrections for 30 days after listing."""
    found = _read("listings.json").get("rows") or {}
    if not found:
        return
    by_name = {(_slug(r["name"]), r.get("close")): r for r in found.values()}
    for row in db.query(IpoRecommendation).filter(IpoRecommendation.sent_at.isnot(None)).all():
        if row.listing_price and row.listing_date and row.listing_date < now.date() - timedelta(days=30):
            continue
        r = found.get(str(row.source_id)) or by_name.get((_slug(row.name), row.close_date.isoformat()))
        if not r:
            continue
        row.listing_date = _day(r.get("listed")) or row.listing_date
        if not r.get("listing_price"):
            continue
        row.listing_price, row.day_close = r["listing_price"], r.get("day_close")
        row.symbol, row.exchange = r.get("symbol"), r.get("exchange")
        row.result_source, row.result_check = r.get("source"), r.get("check")
        row.listing_gain_pct = (round(100 * (row.listing_price / row.issue_price - 1), 2) if row.issue_price
                                else r.get("listing_gain_pct"))
    db.commit()


def status(row: IpoRecommendation, today: date) -> str:
    if row.listing_price:
        return "LISTED"
    due = row.listing_date or row.close_date + timedelta(days=7)
    return "NOT_FOUND" if today > due + timedelta(days=7) else "WAITING"


def as_dict(row: IpoRecommendation, today: date) -> dict:
    out = {c.name: getattr(row, c.name) for c in row.__table__.columns}
    out = {k: v.isoformat() if isinstance(v, (date, datetime)) else v for k, v in out.items()}
    gain = (row.listing_price - row.issue_price) * row.min_shares \
        if row.listing_price and row.issue_price and row.min_shares else None
    day_gain = 100 * (row.day_close / row.issue_price - 1) if row.day_close and row.issue_price else None
    return {**out, "status": status(row, today), "min_amount": row.issue_price * row.min_shares
            if row.issue_price and row.min_shares else None, "min_gain": gain, "day_close_gain_pct": day_gain}


def stats(name: str, rows: list[IpoRecommendation], past: dict | None = None) -> dict:
    """`past`: the same rule on the pipeline's past listings ({n, up, median, worst})."""
    done = [r for r in rows if r.listing_gain_pct is not None]
    gains = [r.listing_gain_pct for r in done]
    miss = [r.listing_gain_pct - r.gmp_pct for r in done if r.gmp_pct is not None]
    return {"name": name, "count": len(rows), "listed": len(done),
            "up_rate": sum(g > 0 for g in gains) / len(gains) if gains else None,
            "median_gain": statistics.median(gains) if gains else None,
            "worst_gain": min(gains) if gains else None,
            "gmp_miss": statistics.mean(abs(m) for m in miss) if miss else None,
            "gmp_bias": statistics.mean(miss) if miss else None,
            "past_n": past["n"] if past else None, "past_up_rate": past["up"] / past["n"] if past else None,
            "past_median": past["median"] if past else None}


def open_now(data: dict, today: date) -> dict:
    """The pipeline's current view of IPOs you can still apply for. Not saved: verdicts can change until the last day."""
    items = []
    for i in data.get("ipos") or []:
        if not i.get("close") or _day(i["close"]) < today:
            continue
        row = IpoRecommendation(key=f"open:{i.get('id') or _slug(i['name'])}")
        _fill(row, i, False)
        items.append(as_dict(row, today))
    return {"updated": data.get("generated"), "items": items}


def overview(db: Session, today: date) -> dict:
    rows = db.query(IpoRecommendation).filter(IpoRecommendation.sent_at.isnot(None)) \
        .order_by(IpoRecommendation.sent_at.desc(), IpoRecommendation.name).all()
    latest = _read("recommendation.json")
    past = latest.get("evidence") or {}
    buy = [r for r in rows if r.verdict in BUY]

    def group(pairs):
        return [stats(n, rs, p) for n, rs, p in pairs if rs]
    return {
        "open": open_now(latest, today),
        "items": [as_dict(r, today) for r in rows],
        "overall": stats("Recommended", buy),
        "by_verdict": group((v, [r for r in rows if r.verdict == v], past.get("verdict", {}).get(v)) for v in VERDICTS),
        "by_type": group((label, [r for r in buy if r.type == t], None) for t, label in KINDS.items()),
        "by_qib": group((f"{label}, QIB {s}", [r for r in rows if r.type == t and r.qib_signal == s],
                         past.get("qib", {}).get(f"{t}|{s}")) for t, label in KINDS.items() for s in SIGNALS),
    }
