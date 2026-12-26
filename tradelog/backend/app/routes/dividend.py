"""Dividends tab: today's list, and how every stock sent on Telegram as a buy has done since (read-only)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import dividend_tracker
from ..db import get_db
from ..security import require_auth

router = APIRouter(prefix="/dividends", dependencies=[Depends(require_auth)])


@router.get("")
def overview(db: Session = Depends(get_db)):
    return dividend_tracker.overview(db)
