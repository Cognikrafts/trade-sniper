"""IPO tab: every IPO sent on Telegram, its listing result and how good the verdicts were (read-only)."""
from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from .. import ipo_tracker
from ..db import get_db
from ..security import require_auth
from ..timeutil import now_ist

router = APIRouter(prefix="/ipo", dependencies=[Depends(require_auth)])


@router.get("/recommendations")
def recommendations(db: Session = Depends(get_db)):
    return ipo_tracker.overview(db, now_ist().date())
