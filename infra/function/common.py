"""Shared helpers for the monitor (main.py) and the Telegram bot (bot.py).

Both Cloud Functions are deployed from the same source and get the same
environment variables, so everything here is read once at import time.
"""
from __future__ import annotations

import base64
import json
import os
import time as _time
from datetime import datetime
from zoneinfo import ZoneInfo

import google.auth
import requests
from google.auth.transport.requests import Request as AuthRequest

import rules

PROJECT = os.environ["PROJECT_ID"]
ZONE = os.environ["ZONE"]
INSTANCE = os.environ["INSTANCE"]
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
CHAT_ID = os.environ["TELEGRAM_CHAT_ID"]
TG_SECRET = os.environ["TELEGRAM_SECRET"]
HOLIDAYS = frozenset(json.loads(os.environ.get("NSE_HOLIDAYS", "[]")))

CFG = rules.Config(
    market_open=rules.hm(os.environ.get("MARKET_OPEN", "09:15")),
    market_close=rules.hm(os.environ.get("MARKET_CLOSE", "15:30")),
    start_open=rules.hm(os.environ.get("START_WINDOW_OPEN", "08:00")),
    schedule_start=rules.hm(os.environ.get("SCHEDULE_START_TIME", "08:00")),
    schedule_stop=rules.hm(os.environ.get("SCHEDULE_STOP_TIME", "17:30")),
    warn_minutes=int(os.environ.get("AUTOSTOP_WARN_MINUTES", "5")),
    force_hours=float(os.environ.get("FORCE_AUTOSTOP_HOURS", "2")),
    force_max_hours=float(os.environ.get("FORCE_MAX_HOURS", "6")),
    holidays=HOLIDAYS,
)

# instance metadata keys written by the bot (Terraform ignores them)
MD_AUTOSTOP = "oa-autostop"          # ISO datetime of the one-time auto-stop
MD_FORCE = "oa-force-stop"           # JSON {"started","stop","max"} of a maintenance session
MD_START_REASON = "oa-start-reason"  # "telegram@<epoch>" / "force@<epoch>"

_creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
_secret_cache: dict[str, tuple[float, str]] = {}


def now() -> datetime:
    return datetime.now(TZ)


def _token() -> str:
    if not _creds.valid:
        _creds.refresh(AuthRequest())
    return _creds.token


def gcp(method: str, url: str, body: dict | None = None) -> dict:
    r = requests.request(method, url, json=body, timeout=20,
                         headers={"Authorization": f"Bearer {_token()}"})
    r.raise_for_status()
    return r.json() if r.content else {}


def secret(name: str, ttl: int = 300) -> str:
    """Latest secret version (cached for ttl seconds in a warm instance)."""
    hit = _secret_cache.get(name)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    res = gcp("GET", f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}"
                     f"/secrets/{name}/versions/latest:access")
    val = base64.b64decode(res["payload"]["data"]).decode().strip()
    _secret_cache[name] = (_time.time(), val)
    return val


def tg(method: str, payload: dict) -> dict:
    r = requests.post(f"https://api.telegram.org/bot{secret(TG_SECRET)}/{method}",
                      json=payload, timeout=20)
    r.raise_for_status()
    return r.json()


def telegram(text: str, buttons: list[list[dict]] | None = None, chat_id: str | None = None) -> dict:
    payload = {"chat_id": chat_id or CHAT_ID, "text": text, "parse_mode": "HTML",
               "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return tg("sendMessage", payload)


# ------------------------------------------------------------------ compute --
def _inst_url() -> str:
    return (f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}"
            f"/zones/{ZONE}/instances/{INSTANCE}")


def instance() -> dict:
    return gcp("GET", _inst_url())


def start_instance() -> dict:
    return gcp("POST", f"{_inst_url()}/start")


def md_get(inst: dict, key: str) -> str | None:
    for it in (inst.get("metadata") or {}).get("items") or []:
        if it.get("key") == key:
            return it.get("value")
    return None


def md_set(changes: dict[str, str | None], retries: int = 3) -> None:
    """Set (str) or delete (None) instance metadata keys, keeping every other key.
    Uses the fingerprint for optimistic locking and retries on a concurrent change."""
    for attempt in range(retries):
        inst = instance()
        md = inst.get("metadata") or {}
        items = [it for it in md.get("items") or [] if it.get("key") not in changes]
        items += [{"key": k, "value": v} for k, v in changes.items() if v is not None]
        try:
            gcp("POST", f"{_inst_url()}/setMetadata",
                {"fingerprint": md.get("fingerprint"), "items": items})
            return
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 412 and attempt < retries - 1:
                continue
            raise


def local_hm(ts: str | None) -> str:
    """RFC3339 timestamp from the Compute API -> local HH:MM (or '?')."""
    d = parse_ts(ts)
    return d.strftime("%H:%M") if d else "?"


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ)
    except ValueError:
        return None


# ---------------------------------------------------- metadata-backed state --
def autostop_target(inst: dict, ref: datetime | None = None) -> datetime | None:
    """Pending one-time auto-stop (None when unset or already past)."""
    t = rules.parse_iso(md_get(inst, MD_AUTOSTOP), TZ)
    ref = ref or now()
    return t if t and t > ref else None


def force_state(inst: dict) -> dict | None:
    raw = md_get(inst, MD_FORCE)
    if not raw:
        return None
    try:
        d = json.loads(raw)
        out = {k: rules.parse_iso(d.get(k), TZ) for k in ("started", "stop", "max")}
    except (ValueError, TypeError, AttributeError):
        return None
    return out if all(out.values()) else None


def force_active(inst: dict, ref: datetime | None = None) -> dict | None:
    """Maintenance session whose auto-stop is still ahead and not handed over
    to a trading day."""
    st = force_state(inst)
    ref = ref or now()
    if not st or st["stop"] <= ref or rules.force_superseded(st["started"], ref, CFG):
        return None
    return st


def start_reason(inst: dict) -> str:
    raw = md_get(inst, MD_START_REASON) or ""
    reason, _, ts = raw.partition("@")
    start = parse_ts(inst.get("lastStartTimestamp"))
    try:
        when = datetime.fromtimestamp(int(ts), TZ)
    except ValueError:
        return "scheduled/manual"
    if start and abs((start - when).total_seconds()) <= 900:
        return {"force": "forced (maintenance)", "telegram": "Telegram /start"}.get(reason, reason)
    return "scheduled/manual"
