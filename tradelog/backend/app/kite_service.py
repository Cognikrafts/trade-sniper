"""Kite Connect login + client.

Flow: frontend asks /api/kite/login-url -> user logs in on kite.zerodha.com ->
Kite redirects to <PUBLIC_BASE_URL>/api/kite/callback?request_token=... ->
we exchange it (needs api_secret, server-side only) for an access_token,
encrypt it and store it. The access token is valid until ~06:00 IST next day.
"""
from datetime import datetime, timedelta

from cryptography.fernet import Fernet
from kiteconnect import KiteConnect
from sqlalchemy.orm import Session

from .config import settings
from .models import KiteSession
from .timeutil import now_ist


class NotConnected(Exception):
    pass


def _fernet() -> Fernet:
    if not settings.fernet_key:
        raise RuntimeError("FERNET_KEY is not set in .env")
    return Fernet(settings.fernet_key.encode())


def _require_keys():
    if not settings.kite_api_key or not settings.kite_api_secret:
        raise RuntimeError("KITE_API_KEY / KITE_API_SECRET are not set in .env")


def login_url() -> str:
    _require_keys()
    return KiteConnect(api_key=settings.kite_api_key).login_url()


def complete_login(db: Session, request_token: str) -> KiteSession:
    _require_keys()
    kite = KiteConnect(api_key=settings.kite_api_key)
    data = kite.generate_session(request_token, api_secret=settings.kite_api_secret)
    db.query(KiteSession).delete()
    s = KiteSession(user_id=data["user_id"], user_name=data.get("user_name"),
                    access_token_enc=_fernet().encrypt(data["access_token"].encode()).decode(),
                    login_at=now_ist())
    db.add(s)
    db.commit()
    return s


def token_expiry(login_at: datetime) -> datetime:
    six = login_at.replace(hour=6, minute=0, second=0, microsecond=0)
    return six if login_at < six else six + timedelta(days=1)


def current_session(db: Session) -> KiteSession | None:
    s = db.query(KiteSession).first()
    if s and now_ist() < token_expiry(s.login_at):
        return s
    return None


def disconnect(db: Session):
    db.query(KiteSession).delete()
    db.commit()


def get_client(db: Session) -> KiteConnect:
    s = current_session(db)
    if not s:
        raise NotConnected("Kite is not connected today. Open Settings and tap Connect Kite.")
    kite = KiteConnect(api_key=settings.kite_api_key)
    kite.set_access_token(_fernet().decrypt(s.access_token_enc.encode()).decode())
    return kite
