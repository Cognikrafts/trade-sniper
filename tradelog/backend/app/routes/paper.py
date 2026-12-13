"""Paper trading API: plans, events, plan-vs-reality stats, external files (read-only; approval is on Telegram)."""
from collections import defaultdict

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from .. import paper
from ..db import get_db
from ..ledger import ledger_row
from ..models import ExternalFile, PaperEvent, PaperPlan
from ..reports import paper_stats
from ..security import require_auth

router = APIRouter(prefix="/paper", dependencies=[Depends(require_auth)])


def _plan(p: PaperPlan) -> dict:
    row = ledger_row(p)
    row.update(run_date=p.run_date.isoformat(), shadow_R=paper.shadow_R(p),
               entry_time=p.entry_time.isoformat() if p.entry_time else None,
               exit_time=p.exit_time.isoformat() if p.exit_time else None)
    return row


@router.get("/plans")
def plans(status: str | None = None, kind: str | None = None, db: Session = Depends(get_db)):
    q = db.query(PaperPlan)
    if status == "active":
        q = q.filter(PaperPlan.status.in_(paper.LIVE + ("AWAITING_APPROVAL",)))
    elif status:
        q = q.filter(PaperPlan.status == status)
    if kind:
        q = q.filter(PaperPlan.kind == kind)
    return [_plan(p) for p in q.order_by(PaperPlan.run_date.desc(), PaperPlan.symbol).limit(500).all()]


@router.get("/plans/{plan_id:path}/events")
def events(plan_id: str, db: Session = Depends(get_db)):
    if not db.get(PaperPlan, plan_id):
        raise HTTPException(404, "Plan not found")
    ev = db.query(PaperEvent).filter(PaperEvent.plan_id == plan_id).order_by(PaperEvent.time).all()
    return [{"time": e.time.isoformat(), "kind": e.kind, "side": e.side, "qty": e.qty, "price": e.price,
             "ltp": e.ltp, "order_id": e.order_id, "message": e.message} for e in ev]


def _stats_rows(groups) -> list[dict]:
    out = []
    for name, ps in sorted(groups.items()):
        s = paper_stats(ps)
        out.append({"name": name, **{k: v for k, v in s.items() if k != "shadow"}, "shadow": s["shadow"]})
    return out


@router.get("/summary")
def summary(db: Session = Depends(get_db)):
    done = db.query(PaperPlan).filter(PaperPlan.status.in_(("CLOSED", "EXPIRED"))).all()
    by_strategy, by_regime, by_kind = defaultdict(list), defaultdict(list), defaultdict(list)
    for p in done:
        by_strategy[p.strategy].append(p)
        by_regime[p.regime or "unknown"].append(p)
        by_kind["Watchlist" if p.kind == "WL" else f"External: {p.source}"].append(p)
    overall = paper_stats(done)
    return {"overall": overall, "by_strategy": _stats_rows(by_strategy), "by_regime": _stats_rows(by_regime),
            "by_source": _stats_rows(by_kind),
            "counts": {s: db.query(PaperPlan).filter(PaperPlan.status == s).count()
                       for s in ("AWAITING_APPROVAL", "PENDING", "OPEN", "T1_DONE", "CLOSED", "EXPIRED", "CANCELLED")}}


@router.get("/external")
def external(db: Session = Depends(get_db)):
    return [{"id": f.id, "source": f.source, "filename": f.filename, "via": f.via, "status": f.status,
             "received_at": f.received_at.isoformat(), "n_valid": f.n_valid, "n_rejected": f.n_rejected,
             "errors": f.errors or []}
            for f in db.query(ExternalFile).order_by(ExternalFile.id.desc()).limit(50).all()]
