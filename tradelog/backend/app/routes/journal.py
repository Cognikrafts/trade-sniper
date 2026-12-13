import os
import uuid
from datetime import date

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..analytics import summary, trade_rows
from ..config import settings
from ..db import get_db
from ..models import DailyReview, JournalTrade, Tag, TradeReview
from ..security import require_auth
from ..sync import import_tradebook_csv, rebuild_journal
from ..timeutil import now_ist

router = APIRouter(dependencies=[Depends(require_auth)])


def _filter(rows, segment=None, status=None, strategy_id=None, outcome=None, tag_id=None,
            holding=None, symbol=None, reviewed=None):
    out = []
    for r in rows:
        if segment and r["segment"] != segment: continue
        if status and r["status"] != status: continue
        if strategy_id and r["strategy_id"] != strategy_id: continue
        if holding and r["holding"] != holding: continue
        if symbol and symbol.upper() not in r["tradingsymbol"]: continue
        if tag_id and tag_id not in [t["id"] for t in r["tags"]]: continue
        if reviewed is not None and r["reviewed"] != reviewed: continue
        if outcome == "win" and not (r["net_pnl"] is not None and r["net_pnl"] > 0): continue
        if outcome == "loss" and not (r["net_pnl"] is not None and r["net_pnl"] <= 0): continue
        out.append(r)
    return out


@router.get("/trades")
def list_trades(start: date | None = None, end: date | None = None, segment: str | None = None,
                status: str | None = None, strategy_id: int | None = None, outcome: str | None = None,
                tag_id: int | None = None, holding: str | None = None, symbol: str | None = None,
                reviewed: bool | None = None, account: str | None = None, db: Session = Depends(get_db)):
    rows = trade_rows(db, start, end, account)
    return _filter(rows, segment, status, strategy_id, outcome, tag_id, holding, symbol, reviewed)


@router.get("/dashboard")
def dashboard(start: date | None = None, end: date | None = None, segment: str | None = None,
              strategy_id: int | None = None, account: str | None = None, db: Session = Depends(get_db)):
    rows = _filter(trade_rows(db, start, end, account), segment=segment, strategy_id=strategy_id)
    return summary(rows)


class ReviewIn(BaseModel):
    strategy_id: int | None = None
    emotion: str | None = None
    followed_plan: bool | None = None
    rules_checked: list[str] | None = None
    rating: int | None = None
    stop_loss: float | None = None
    target: float | None = None
    charges: float | None = None
    notes: str | None = None
    tag_ids: list[int] = []


@router.put("/trades/{key:path}/review")
def save_review(key: str, body: ReviewIn, db: Session = Depends(get_db)):
    if not db.get(JournalTrade, key):
        raise HTTPException(404, "Trade not found")
    rv = db.get(TradeReview, key) or TradeReview(trade_key=key)
    for f in ("strategy_id", "emotion", "followed_plan", "rules_checked", "rating",
              "stop_loss", "target", "charges", "notes"):
        setattr(rv, f, getattr(body, f))
    rv.tags = db.query(Tag).filter(Tag.id.in_(body.tag_ids)).all() if body.tag_ids else []
    rv.updated_at = now_ist()
    db.add(rv)
    db.commit()
    return {"ok": True}


@router.post("/trades/{key:path}/screenshot")
async def upload_screenshot(key: str, file: UploadFile = File(...), db: Session = Depends(get_db)):
    if not db.get(JournalTrade, key):
        raise HTTPException(404, "Trade not found")
    ext = os.path.splitext(file.filename or "")[1].lower()
    if ext not in (".png", ".jpg", ".jpeg", ".webp"):
        raise HTTPException(400, "Only png/jpg/webp images")
    os.makedirs(settings.upload_dir, exist_ok=True)
    name = f"{uuid.uuid4().hex}{ext}"
    with open(os.path.join(settings.upload_dir, name), "wb") as fh:
        fh.write(await file.read())
    rv = db.get(TradeReview, key) or TradeReview(trade_key=key)
    rv.screenshot = name
    rv.updated_at = now_ist()
    db.add(rv)
    db.commit()
    return {"screenshot": name}


@router.post("/import/tradebook")
async def import_tradebook(file: UploadFile = File(...), db: Session = Depends(get_db)):
    content = await file.read()
    # keep a copy of every imported file (./data/imports on the host)
    if os.path.isdir(settings.import_dir):
        fname = os.path.basename(file.filename or "tradebook.csv")
        with open(os.path.join(settings.import_dir, f"{now_ist():%Y%m%d_%H%M%S}_{fname}"), "wb") as fh:
            fh.write(content)
    return import_tradebook_csv(db, content)


@router.post("/journal/rebuild")
def rebuild(db: Session = Depends(get_db)):
    return {"journal_trades": rebuild_journal(db)}

# ---------------------------------------------------------------- daily review

class DailyIn(BaseModel):
    premarket_plan: str | None = None
    market_bias: str | None = None
    nifty_change_pct: float | None = None
    lessons: str | None = None
    mood: str | None = None
    rules_score: int | None = None
    notes: str | None = None


def _daily_dict(d: DailyReview | None, day: date) -> dict:
    base = {"date": day.isoformat()}
    if d:
        base.update({k: getattr(d, k) for k in DailyIn.model_fields})
    return base


@router.get("/daily-reviews")
def list_daily(db: Session = Depends(get_db)):
    items = db.query(DailyReview).order_by(DailyReview.date.desc()).limit(60).all()
    return [_daily_dict(d, d.date) for d in items]


@router.get("/daily-reviews/{day}")
def get_daily(day: date, db: Session = Depends(get_db)):
    rows = trade_rows(db, day, day)
    s = summary(rows)
    return {"review": _daily_dict(db.get(DailyReview, day), day), "kpis": s["kpis"], "trades": rows}


@router.put("/daily-reviews/{day}")
def save_daily(day: date, body: DailyIn, db: Session = Depends(get_db)):
    d = db.get(DailyReview, day) or DailyReview(date=day)
    for k, v in body.model_dump().items():
        setattr(d, k, v)
    d.updated_at = now_ist()
    db.add(d)
    db.commit()
    return {"ok": True}
