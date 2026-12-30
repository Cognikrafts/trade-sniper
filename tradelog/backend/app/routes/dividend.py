"""Dividends tab: today's list, and how every stock sent on Telegram as a buy has done since. Only /money changes something."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from .. import accumulator, dividend_tracker
from ..db import get_db
from ..security import require_auth
from ..timeutil import now_ist

router = APIRouter(prefix="/dividends", dependencies=[Depends(require_auth)])


@router.get("")
def overview(db: Session = Depends(get_db)):
    return dividend_tracker.overview(db)


@router.get("/accumulation")
def accumulation(db: Session = Depends(get_db)):
    """The dividend buyer's real purchases: money, holdings, yields and orders (read-only). Practice is left out."""
    return accumulator.overview(db, now_ist(), "live")


class Money(BaseModel):
    amount: int = Field(ge=-10_000_000, le=10_000_000)      # whole rupees; negative takes money out again


@router.get("/cash")
def cash(db: Session = Depends(get_db)):
    """Free cash in Kite now, or the last known amount while Kite is not connected."""
    return accumulator.available(db, now_ist())


@router.get("/funds")
def funds(db: Session = Depends(get_db)):
    """Free cash in Kite and how much of it can be added to the dividend buyer's pot."""
    try:
        return accumulator.funds(db, now_ist())
    except accumulator.Blocked as e:
        raise HTTPException(409, str(e))


@router.post("/money")
def add_money(body: Money, db: Session = Depends(get_db)):
    try:
        return {"message": accumulator.add_money(db, body.amount, now_ist())}
    except accumulator.Blocked as e:
        raise HTTPException(409, str(e))
