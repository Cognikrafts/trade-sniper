import hmac

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import kite_service, reports, telegram_bot
from ..config import settings
from ..db import get_db
from ..models import SyncLog
from ..security import make_token, require_auth
from ..sync import sync_kite

router = APIRouter()


class LoginIn(BaseModel):
    password: str


@router.post("/auth/login")
def login(body: LoginIn):
    if not hmac.compare_digest(body.password, settings.app_password):
        raise HTTPException(401, "Wrong password")
    return {"token": make_token()}


@router.get("/kite/status", dependencies=[Depends(require_auth)])
def kite_status(db: Session = Depends(get_db)):
    s = kite_service.current_session(db)
    last = db.query(SyncLog).order_by(SyncLog.id.desc()).first()
    return {
        "connected": bool(s),
        "user_id": s.user_id if s else None,
        "user_name": s.user_name if s else None,
        "login_at": s.login_at.isoformat() if s else None,
        "expires_at": kite_service.token_expiry(s.login_at).isoformat() if s else None,
        "last_sync": {"run_at": last.run_at.isoformat(), "status": last.status, "kind": last.kind,
                      "message": last.message} if last else None,
    }


@router.get("/kite/login-url", dependencies=[Depends(require_auth)])
def kite_login_url():
    try:
        return {"url": kite_service.login_url()}
    except RuntimeError as e:
        raise HTTPException(500, str(e))


@router.get("/kite/callback")
def kite_callback(request_token: str | None = None, status: str | None = None,
                  db: Session = Depends(get_db)):
    """Kite redirects the browser here. Register <PUBLIC_BASE_URL>/api/kite/callback
    as the Redirect URL in the Kite developer console."""
    base = settings.public_base_url.rstrip("/")
    if status != "success" or not request_token:
        return RedirectResponse(f"{base}/settings?kite=failed")
    try:
        s = kite_service.complete_login(db, request_token)
    except Exception as e:  # noqa
        return RedirectResponse(f"{base}/settings?kite=failed&reason={type(e).__name__}")
    telegram_bot.send(f"✅ Kite connected as {s.user_id}.")
    try:
        sync_kite(db)  # first sync right after login
    except Exception:
        pass
    return RedirectResponse(f"{base}/settings?kite=connected")


@router.post("/kite/disconnect", dependencies=[Depends(require_auth)])
def kite_disconnect(db: Session = Depends(get_db)):
    kite_service.disconnect(db)
    return {"ok": True}


@router.post("/sync", dependencies=[Depends(require_auth)])
def sync_now(db: Session = Depends(get_db)):
    try:
        return sync_kite(db)
    except kite_service.NotConnected as e:
        raise HTTPException(409, str(e))
    except Exception as e:
        raise HTTPException(502, f"Sync failed: {e}")


@router.get("/sync/logs", dependencies=[Depends(require_auth)])
def sync_logs(db: Session = Depends(get_db)):
    logs = db.query(SyncLog).order_by(SyncLog.id.desc()).limit(30).all()
    return [{"run_at": l.run_at.isoformat(), "kind": l.kind, "status": l.status,
             "records": l.records, "message": l.message} for l in logs]


@router.post("/telegram/test", dependencies=[Depends(require_auth)])
def telegram_test(kind: str = "ping", db: Session = Depends(get_db)):
    """Send a test message: kind = ping | daily | weekly | login."""
    if not telegram_bot.can_send():
        raise HTTPException(409, "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env")
    text = {"daily": lambda: reports.daily_report(db), "weekly": lambda: reports.weekly_report(db),
            "login": telegram_bot.login_message}.get(kind, lambda: "👋 TradeLog bot is working.")()
    if not telegram_bot.send(text):
        raise HTTPException(502, "Telegram send failed, check the backend log")
    return {"ok": True}
