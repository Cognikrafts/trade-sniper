"""Market holidays: the year's list and whether the market is open now (read-only)."""
from fastapi import APIRouter, Depends, Query

from .. import holidays
from ..security import require_auth
from ..timeutil import now_ist

router = APIRouter(prefix="/holidays", dependencies=[Depends(require_auth)])


@router.get("")
def overview(year: int | None = Query(None, ge=2000, le=2100)):
    return holidays.overview(now_ist(), year)


@router.get("/status")
def status():
    return holidays.status(now_ist())
