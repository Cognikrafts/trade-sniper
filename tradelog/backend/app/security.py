from datetime import datetime, timedelta, timezone

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import settings

_bearer = HTTPBearer(auto_error=False)


def make_token() -> str:
    exp = datetime.now(timezone.utc) + timedelta(days=settings.jwt_days)
    return jwt.encode({"sub": "owner", "exp": exp}, settings.jwt_secret, algorithm="HS256")


def require_auth(cred: HTTPAuthorizationCredentials | None = Depends(_bearer)):
    if not cred:
        raise HTTPException(401, "Not logged in")
    try:
        jwt.decode(cred.credentials, settings.jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(401, "Session expired, please log in again")
