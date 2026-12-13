"""Shared helpers for the off-VM monitor (main.py) and the control bot (bot.py).
Both Cloud Functions are deployed from the same zip with the same environment. Ported from infra/function/common.py.

Two Telegram bots:
  * tradelog bot (token TELEGRAM_BOT_TOKEN in the tradelog-env secret): the monitor's alerts.
  * control bot (secret control-bot-token): /start /stop /autostop /status and their buttons. A separate bot
    because tradelog's bot polls on the VM, and a bot can't poll and use a webhook at the same time.
Both talk to the same private chat: TELEGRAM_CHAT_ID from tradelog-env.

Holidays come from the NSE CSVs in gs://<data bucket>/market_data/reference/holidays/ (the same files the VM uses).
"""
from __future__ import annotations

import base64
import json
import os
import re
import time as _time
import urllib.parse
from datetime import datetime
from zoneinfo import ZoneInfo

import google.auth
import requests
from google.auth.transport.requests import Request as AuthRequest

import rules

PROJECT = os.environ.get("PROJECT_ID", "")
ZONE = os.environ.get("ZONE", "")
INSTANCE = os.environ.get("INSTANCE", "")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
BUCKET = os.environ.get("DATA_BUCKET", "")
ENV_SECRET = os.environ.get("TELEGRAM_SECRET", "tradelog-env")
BOT_SECRET = os.environ.get("CONTROL_BOT_SECRET", "control-bot-token")
HOLIDAY_PREFIX = "market_data/reference/holidays/"

# instance metadata keys written by the bot and the VM agent (Terraform ignores them)
MD_AUTOSTOP = "ts-autostop"          # ISO datetime of the one-time auto-stop
MD_FORCE = "ts-force-stop"           # JSON {"started","stop","max"} of a maintenance session
MD_START_REASON = "ts-start-reason"  # "telegram@<epoch>" / "force@<epoch>"
MD_STOP_REASON = "ts-stop-reason"    # "<reason>@<epoch>", written by the VM agent before it stops the VM

_creds = None
_cache: dict[str, tuple[float, object]] = {}


def now() -> datetime:
    return datetime.now(TZ)


def _cached(key: str, ttl: float, fn):
    hit = _cache.get(key)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    val = fn()
    _cache[key] = (_time.time(), val)
    return val


# ------------------------------------------------------------------ GCP --
def _token() -> str:
    global _creds
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(AuthRequest())
    return _creds.token


def gcp(method: str, url: str, body: dict | None = None, raw: bool = False, missing_ok: bool = False):
    r = requests.request(method, url, json=body, timeout=20, headers={"Authorization": f"Bearer {_token()}"})
    if missing_ok and r.status_code == 404:
        return None
    r.raise_for_status()
    if raw:
        return r.content
    return r.json() if r.content else {}


def secret(name: str, ttl: int = 300) -> str:
    """Latest secret version ('' if it has no value yet), cached in a warm instance."""
    def get():
        res = gcp("GET", f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}"
                         f"/secrets/{name}/versions/latest:access", missing_ok=True)
        return base64.b64decode(res["payload"]["data"]).decode().strip() if res else ""
    return _cached(f"secret:{name}", ttl, get)


def gcs_read(name: str) -> str | None:
    url = f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/{urllib.parse.quote(name, safe='')}?alt=media"
    data = gcp("GET", url, raw=True, missing_ok=True)
    return None if data is None else data.decode("utf-8", "replace")


def gcs_list(prefix: str) -> list[str]:
    names, token = [], None
    while True:
        q = {"prefix": prefix, "fields": "items(name),nextPageToken"}
        if token:
            q["pageToken"] = token
        res = gcp("GET", f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o?{urllib.parse.urlencode(q)}") or {}
        names += [i["name"] for i in res.get("items", [])]
        token = res.get("nextPageToken")
        if not token:
            return names


# ------------------------------------------------------------------ Telegram --
def _envval(text: str, key: str) -> str:
    m = re.search(rf"^{key}=(.*)$", text or "", re.M)
    return m.group(1).strip().strip("'\"") if m else ""


def chat_id() -> str:
    return _envval(secret(ENV_SECRET), "TELEGRAM_CHAT_ID")


def _send(token: str, method: str, payload: dict) -> dict:
    r = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=payload, timeout=20)
    r.raise_for_status()
    return r.json()


def alert(text: str) -> None:
    """Monitor alert from the tradelog bot (plain text)."""
    env = secret(ENV_SECRET)
    token, chat = _envval(env, "TELEGRAM_BOT_TOKEN"), _envval(env, "TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("alert: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in tradelog-env")
        return
    _send(token, "sendMessage", {"chat_id": chat, "text": text, "disable_web_page_preview": True})


def bot_token() -> str:
    return secret(BOT_SECRET)


def tg(method: str, payload: dict) -> dict:
    """Control-bot API call."""
    return _send(bot_token(), method, payload)


def telegram(text: str, buttons: list[list[dict]] | None = None) -> dict:
    """Control-bot message (HTML) to the owner's chat, optionally with inline buttons."""
    payload = {"chat_id": chat_id(), "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    return tg("sendMessage", payload)


# ------------------------------------------------------------------ calendar --
def holidays() -> frozenset:
    """All NSE holiday dates in the bucket ("YYYY-MM-DD"), cached 10 min."""
    def load():
        out: set[str] = set()
        for name in gcs_list(HOLIDAY_PREFIX):
            if name.lower().endswith(".csv"):
                out |= rules.parse_holiday_csv(gcs_read(name) or "")
        return frozenset(out)
    return _cached("holidays", 600, load)


def cfg() -> rules.Config:
    e = os.environ.get
    return rules.Config(
        market_open=rules.hm(e("MARKET_OPEN", "09:15")),
        market_close=rules.hm(e("MARKET_CLOSE", "15:30")),
        start_open=rules.hm(e("START_WINDOW_OPEN", "06:00")),
        schedule_start=rules.hm(e("SCHEDULE_START_TIME", "06:45")),
        schedule_stop=rules.hm(e("SCHEDULE_STOP_TIME", "17:30")),
        warn_minutes=int(e("AUTOSTOP_WARN_MINUTES", "5")),
        force_hours=float(e("FORCE_AUTOSTOP_HOURS", "2")),
        force_max_hours=float(e("FORCE_MAX_HOURS", "6")),
        holidays=holidays(),
    )


# ------------------------------------------------------------------ compute --
def _inst_url() -> str:
    return f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}/zones/{ZONE}/instances/{INSTANCE}"


def instance() -> dict:
    return gcp("GET", _inst_url(), missing_ok=True) or {"status": "NOT_FOUND"}


def start_instance() -> dict:
    return gcp("POST", f"{_inst_url()}/start")


def md_get(inst: dict, key: str) -> str | None:
    for it in (inst.get("metadata") or {}).get("items") or []:
        if it.get("key") == key:
            return it.get("value")
    return None


def md_set(changes: dict[str, str | None], retries: int = 3) -> None:
    """Set (str) or delete (None) instance metadata keys, keeping every other key (fingerprint-locked)."""
    for attempt in range(retries):
        md = instance().get("metadata") or {}
        items = [it for it in md.get("items") or [] if it.get("key") not in changes]
        items += [{"key": k, "value": v} for k, v in changes.items() if v is not None]
        try:
            gcp("POST", f"{_inst_url()}/setMetadata", {"fingerprint": md.get("fingerprint"), "items": items})
            return
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code == 412 and attempt < retries - 1:
                continue
            raise


def parse_ts(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ)
    except ValueError:
        return None


def local_hm(ts: str | None) -> str:
    d = parse_ts(ts)
    return d.strftime("%H:%M") if d else "?"


# ---------------------------------------------------- metadata-backed state --
def autostop_target(inst: dict, ref: datetime | None = None) -> datetime | None:
    t = rules.parse_iso(md_get(inst, MD_AUTOSTOP), TZ)
    return t if t and t > (ref or now()) else None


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


def force_active(inst: dict, ref: datetime | None = None, config: rules.Config | None = None) -> dict | None:
    """Maintenance session whose auto-stop is still ahead and not handed over to a trading day."""
    st = force_state(inst)
    ref = ref or now()
    if not st or st["stop"] <= ref or rules.force_superseded(st["started"], ref, config or cfg()):
        return None
    return st


def _reason_near(raw: str | None, ts: str | None, labels: dict | None = None) -> str | None:
    reason, _, epoch = (raw or "").rpartition("@")
    at = parse_ts(ts)
    try:
        when = datetime.fromtimestamp(int(epoch), TZ)
    except ValueError:
        return None
    if reason and at and abs((at - when).total_seconds()) <= 900:
        return (labels or {}).get(reason, reason)
    return None


def start_reason(inst: dict) -> str:
    return _reason_near(md_get(inst, MD_START_REASON), inst.get("lastStartTimestamp"),
                        {"force": "maintenance /start force", "telegram": "Telegram /start"}) or "schedule/manual"


def stop_reason(inst: dict) -> str | None:
    """Why the VM agent stopped the VM last time (Telegram /stop, auto-stop HH:MM, maintenance auto-stop);
    None for schedule, day-end or console stops."""
    return _reason_near(md_get(inst, MD_STOP_REASON), inst.get("lastStopTimestamp"))


def stopped_on(inst: dict, d) -> bool:
    t = parse_ts(inst.get("lastStopTimestamp"))
    return bool(t and t.date() == d)
