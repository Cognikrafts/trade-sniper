from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..db import get_db
from ..models import FundsSnapshot, HoldingSnapshot, PositionSnapshot, Strategy, Tag
from ..security import require_auth

router = APIRouter(dependencies=[Depends(require_auth)])


class StrategyIn(BaseModel):
    name: str
    description: str | None = None
    rules: list[str] = []
    active: bool = True


def _s(s: Strategy):
    return {"id": s.id, "name": s.name, "description": s.description, "rules": s.rules or [], "active": s.active}


@router.get("/strategies")
def strategies(db: Session = Depends(get_db)):
    return [_s(s) for s in db.query(Strategy).order_by(Strategy.name).all()]


@router.post("/strategies")
def create_strategy(body: StrategyIn, db: Session = Depends(get_db)):
    if db.query(Strategy).filter(Strategy.name == body.name).first():
        raise HTTPException(400, "Strategy already exists")
    s = Strategy(**body.model_dump())
    db.add(s)
    db.commit()
    return _s(s)


@router.put("/strategies/{sid}")
def update_strategy(sid: int, body: StrategyIn, db: Session = Depends(get_db)):
    s = db.get(Strategy, sid)
    if not s:
        raise HTTPException(404, "Not found")
    for k, v in body.model_dump().items():
        setattr(s, k, v)
    db.commit()
    return _s(s)


class TagIn(BaseModel):
    name: str
    kind: str = "MISTAKE"


@router.get("/tags")
def tags(db: Session = Depends(get_db)):
    return [{"id": t.id, "name": t.name, "kind": t.kind} for t in db.query(Tag).order_by(Tag.kind, Tag.name)]


@router.post("/tags")
def create_tag(body: TagIn, db: Session = Depends(get_db)):
    t = Tag(name=body.name.strip(), kind=body.kind.upper())
    db.add(t)
    db.commit()
    return {"id": t.id, "name": t.name, "kind": t.kind}


@router.delete("/tags/{tid}")
def delete_tag(tid: int, db: Session = Depends(get_db)):
    t = db.get(Tag, tid)
    if t:
        db.delete(t)
        db.commit()
    return {"ok": True}


@router.get("/portfolio")
def portfolio(db: Session = Depends(get_db)):
    hd = db.query(func.max(HoldingSnapshot.date)).scalar()
    pd = db.query(func.max(PositionSnapshot.date)).scalar()
    fd = db.query(func.max(FundsSnapshot.date)).scalar()
    holdings = db.query(HoldingSnapshot).filter(HoldingSnapshot.date == hd).all() if hd else []
    positions = db.query(PositionSnapshot).filter(PositionSnapshot.date == pd).all() if pd else []
    funds = db.get(FundsSnapshot, fd) if fd else None
    invested = sum((h.average_price or 0) * h.quantity for h in holdings)
    current = sum((h.last_price or 0) * h.quantity for h in holdings)
    return {
        "as_of": hd.isoformat() if hd else None,
        "funds": {"net": funds.net, "available_cash": funds.available_cash, "utilised": funds.utilised} if funds else None,
        "totals": {"invested": round(invested, 2), "current": round(current, 2),
                   "pnl": round(current - invested, 2),
                   "pnl_pct": round(100 * (current - invested) / invested, 2) if invested else 0},
        "holdings": [{"tradingsymbol": h.tradingsymbol, "exchange": h.exchange, "quantity": h.quantity,
                      "average_price": h.average_price, "last_price": h.last_price, "pnl": h.pnl,
                      "day_change_pct": h.day_change_pct,
                      "value": round((h.last_price or 0) * h.quantity, 2)} for h in holdings],
        "positions": [{"tradingsymbol": p.tradingsymbol, "exchange": p.exchange, "product": p.product,
                       "quantity": p.quantity, "average_price": p.average_price, "last_price": p.last_price,
                       "pnl": p.pnl, "m2m": p.m2m} for p in positions],
    }
