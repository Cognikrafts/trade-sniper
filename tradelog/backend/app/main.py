import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from . import scheduler, telegram_bot
from .config import settings
from .db import Base, SessionLocal, engine, ensure_columns
from .routes import auth_kite, dividend, holidays, ipo, journal, meta, paper
from .seed import seed

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # create_all only creates missing tables. When you later change columns,
    # add Alembic migrations (see README > Changing the schema).
    Base.metadata.create_all(engine)
    ensure_columns()
    with SessionLocal() as db:
        seed(db)
    if settings.enable_scheduler:
        scheduler.start()
        telegram_bot.start()
    yield
    telegram_bot.stop()
    scheduler.stop()


app = FastAPI(title="TradeLog India", lifespan=lifespan, docs_url="/api/docs", openapi_url="/api/openapi.json")

app.include_router(auth_kite.router, prefix="/api")
app.include_router(journal.router, prefix="/api")
app.include_router(meta.router, prefix="/api")
app.include_router(paper.router, prefix="/api")
app.include_router(ipo.router, prefix="/api")
app.include_router(dividend.router, prefix="/api")
app.include_router(holidays.router, prefix="/api")


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/health/detail")
def health_detail():
    """One call for the VM's ready report and watchdog (reached only from the VM / tailnet).
    Every part is best-effort: a failing check reports an error instead of failing the request."""
    from . import kite_service, openalgo_client, paper, scheduler
    from .db import SessionLocal
    from .models import PaperPlan
    from .timeutil import now_ist

    today = now_ist().date()
    out: dict = {"ok": True, "time": now_ist().isoformat(timespec="seconds"),
                 "telegram": bool(settings.telegram_bot_token and settings.telegram_chat_id),
                 "paper_only": settings.paper_only,
                 "executor_heartbeat_age_s": scheduler.heartbeat_age(),
                 "plan_ready": paper.plan_ready(today),
                 "calls_sent": os.path.exists(scheduler._marker("calls_sent", today)),
                 "day_done": os.path.exists(scheduler._marker("day_done", today))}
    db = SessionLocal()
    try:
        try:
            s = kite_service.current_session(db)
            out["kite"] = {"connected": bool(s)}  # no account details: this endpoint has no login
        except Exception as e:
            out["kite"] = {"error": str(e)[:200]}
        try:
            rows = db.query(PaperPlan.status).filter(PaperPlan.status.in_(paper.LIVE)).all()
            counts: dict = {}
            for (st,) in rows:
                counts[st] = counts.get(st, 0) + 1
            out["paper_plans"] = counts
        except Exception as e:
            out["paper_plans"] = {"error": str(e)[:200]}
    finally:
        db.close()
    if openalgo_client.enabled():
        try:
            oa = openalgo_client.OpenAlgo(timeout=5)
            out["openalgo"] = {"broker_connected": oa.broker_connected(), "analyzer": oa.analyzer_mode()}
        except Exception as e:
            out["openalgo"] = {"error": str(e)[:200]}
    else:
        out["openalgo"] = None
    return out


os.makedirs(settings.upload_dir, exist_ok=True)
# Screenshots use random file names; reachable only on your LAN/Tailscale.
app.mount("/api/uploads", StaticFiles(directory=settings.upload_dir), name="uploads")
