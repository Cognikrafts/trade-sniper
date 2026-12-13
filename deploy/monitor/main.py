"""Off-VM monitor for the paper-trading VM: Cloud Function (gen2, HTTP), called by Cloud Scheduler.

The VM reports on itself (VM up, pipeline, pre-market READY, watchdog, day-end, VM stopping). This
function covers what the VM cannot say: that it did not start, went silent, or did not stop.
It reads the VM's state from the Compute API and the status objects the VM writes to
gs://<data bucket>/status/<date>/ (boot, ready, pipeline_ok, day_end, ...).

    {"action": "morning"}  07:20 Mon-Fri  trading day: VM RUNNING and its boot report written?
                                         holiday: VM must be off (unless the stay-on marker is set)
    {"action": "ready"}    09:25 Mon-Fri  trading day: did the VM send its pre-market report?
    {"action": "evening"}  18:00 daily    VM stopped? Trading day: one-line "day closed" with ledger/backup
                                         check. Weekend: alert if running. Fridays: weekly GCP cost and
                                         holiday-file check (next year's file from December).
    {"action": "billing"}  manual test of the cost message

Telegram uses the tradelog bot: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are read from the tradelog-env
secret at run time, so no token is stored in Terraform or in the function's settings.
"""
from __future__ import annotations

import base64
import calendar
import csv
import io
import json
import os
import re
import urllib.parse
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import functions_framework
import google.auth
import requests
from google.auth.transport.requests import Request as AuthRequest

PROJECT = os.environ.get("PROJECT_ID", "")
ZONE = os.environ.get("ZONE", "")
INSTANCE = os.environ.get("INSTANCE", "")
TZ = ZoneInfo(os.environ.get("TIMEZONE", "Asia/Kolkata"))
BUCKET = os.environ.get("DATA_BUCKET", "")
TG_SECRET = os.environ.get("TELEGRAM_SECRET", "tradelog-env")
CONFIRM_SUCCESS = os.environ.get("CONFIRM_SUCCESS", "true").lower() == "true"
BUDGET_SUB = os.environ.get("BUDGET_SUB", "")
BUDGET_AMOUNT = float(os.environ.get("BUDGET_AMOUNT", "0") or 0)
BUDGET_CURRENCY = os.environ.get("BUDGET_CURRENCY", "INR")
BILLING_WEEKDAY = os.environ.get("BILLING_WEEKDAY", "Fri")[:3].title()
HOLIDAY_PREFIX = "market_data/reference/holidays/"

_creds = None


# ------------------------------------------------------------------ GCP helpers --
def _token() -> str:
    global _creds
    if _creds is None:
        _creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
    if not _creds.valid:
        _creds.refresh(AuthRequest())
    return _creds.token


def _gcp(method: str, url: str, body: dict | None = None, raw: bool = False):
    r = requests.request(method, url, json=body, timeout=20, headers={"Authorization": f"Bearer {_token()}"})
    if r.status_code == 404:
        return None
    r.raise_for_status()
    if raw:
        return r.content
    return r.json() if r.content else {}


def gcs_read(name: str) -> str | None:
    url = (f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o/"
           f"{urllib.parse.quote(name, safe='')}?alt=media")
    data = _gcp("GET", url, raw=True)
    return None if data is None else data.decode("utf-8", "replace")


def gcs_list(prefix: str) -> list[str]:
    names, token = [], None
    while True:
        q = {"prefix": prefix, "fields": "items(name),nextPageToken"}
        if token:
            q["pageToken"] = token
        res = _gcp("GET", f"https://storage.googleapis.com/storage/v1/b/{BUCKET}/o?{urllib.parse.urlencode(q)}") or {}
        names += [i["name"] for i in res.get("items", [])]
        token = res.get("nextPageToken")
        if not token:
            return names


def instance() -> dict:
    return _gcp("GET", f"https://compute.googleapis.com/compute/v1/projects/{PROJECT}"
                       f"/zones/{ZONE}/instances/{INSTANCE}") or {"status": "NOT_FOUND"}


# ------------------------------------------------------------------ Telegram --
def _envval(text: str, key: str) -> str:
    m = re.search(rf"^{key}=(.*)$", text, re.M)
    return m.group(1).strip().strip("'\"") if m else ""


def telegram(text: str) -> None:
    res = _gcp("GET", f"https://secretmanager.googleapis.com/v1/projects/{PROJECT}"
                      f"/secrets/{TG_SECRET}/versions/latest:access")
    if not res:
        print("telegram: secret has no value")
        return
    env = base64.b64decode(res["payload"]["data"]).decode()
    token, chat = _envval(env, "TELEGRAM_BOT_TOKEN"), _envval(env, "TELEGRAM_CHAT_ID")
    if not token or not chat:
        print("telegram: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in the secret")
        return
    r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage", timeout=20,
                      json={"chat_id": chat, "text": text, "disable_web_page_preview": True})
    r.raise_for_status()


# ------------------------------------------------------------------ calendar --
def parse_date(s: str) -> date | None:
    s = (s or "").strip()
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def holidays(year: int) -> set[date] | None:
    """NSE holidays of `year` from the data bucket, or None if there is no file for that year."""
    files = [n for n in gcs_list(HOLIDAY_PREFIX) if str(year) in n.rsplit("/", 1)[-1] and n.endswith(".csv")]
    if not files:
        return None
    out: set[date] = set()
    for name in files:
        rows = list(csv.DictReader(io.StringIO(gcs_read(name) or "")))
        if not rows:
            continue
        cols = list(rows[0].keys())
        norm = {c: re.sub(r"[^a-z]", "", (c or "").lower()) for c in cols}
        col = next((c for c in cols if norm[c] in ("date", "holidaydate", "tradingdate")), None) \
            or next((c for c in cols if norm[c].startswith("date")), None)
        if not col:
            continue
        out |= {d for r in rows if (d := parse_date(r.get(col)))}
    return out


def trading_day(d: date) -> tuple[bool, str]:
    if d.weekday() >= 5:
        return False, "weekend"
    h = holidays(d.year)
    if h is None:
        return True, f"no holiday file for {d.year}: treated as a trading day"
    return (False, "NSE holiday") if d in h else (True, "trading day")


# ------------------------------------------------------------------ text helpers --
def hm(ts: str | None) -> str:
    if not ts:
        return "?"
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ).strftime("%H:%M")
    except ValueError:
        return "?"


def on_date(ts: str | None, d: date) -> bool:
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(TZ).date() == d
    except (AttributeError, ValueError):
        return False


def cmd(verb: str) -> str:
    return f"gcloud compute instances {verb} {INSTANCE} --zone {ZONE} --project {PROJECT}"


def stay_on() -> bool:
    return gcs_read("control/no-auto-stop") is not None


def status_obj(d: date, name: str) -> str | None:
    return gcs_read(f"status/{d:%Y-%m-%d}/{name}")


def money(x: float, cur: str) -> str:
    return {"INR": "₹", "USD": "$", "EUR": "€"}.get(cur, cur + " ") + f"{x:,.2f}"


# ------------------------------------------------------------------ actions --
def morning() -> str:
    now = datetime.now(TZ)
    today = now.date()
    ok, why = trading_day(today)
    inst = instance()
    status = inst.get("status", "UNKNOWN")

    if not ok:
        if status == "RUNNING" and not stay_on():
            telegram(f"🚨 {today} is not a trading day ({why}) but the VM is RUNNING (billing).\n"
                     f"It should have powered itself off. Stop it:\n{cmd('stop')}")
            return f"not trading, alerted {status}"
        return f"not trading ({why}): {status}"

    if status != "RUNNING":
        telegram(f"🚨 VM NOT running at {now:%H:%M} on a trading day ({today}).\n"
                 f"Status: {status} · last start {hm(inst.get('lastStartTimestamp'))}\n"
                 f"No pipeline, no paper trading until it runs. Start it:\n{cmd('start')}")
        return f"alerted {status}"
    if status_obj(today, "boot") is None:
        started = hm(inst.get("lastStartTimestamp"))
        telegram(f"⚠️ VM is RUNNING (since {started}) but sent no boot report by {now:%H:%M}.\n"
                 "The startup script may be stuck or failed. Check:\n"
                 f"gcloud compute ssh {INSTANCE} --zone {ZONE} --project {PROJECT} --tunnel-through-iap "
                 "--command 'sudo journalctl -u google-startup-scripts -b | tail -50'")
        return "running, no boot report"
    return "ok"


def ready() -> str:
    now = datetime.now(TZ)
    today = now.date()
    ok, why = trading_day(today)
    if not ok:
        return f"not trading ({why})"
    inst = instance()
    status = inst.get("status", "UNKNOWN")
    if status != "RUNNING":
        telegram(f"🚨 {now:%H:%M}: market opens at 09:15 and the VM is {status}.\nStart it:\n{cmd('start')}")
        return f"alerted {status}"
    if status_obj(today, "ready") is None:
        telegram(f"🚨 {now:%H:%M}: no pre-market report from the VM today.\n"
                 "tradelog or the VM scripts may be down: the paper executor may not be running.\n"
                 "Check from your phone: /status to the bot. On the VM: sudo stack ps")
        return "no ready report"
    return "ok"


def evening() -> str:
    now = datetime.now(TZ)
    today = now.date()
    results = []
    try:
        inst = instance()
        status = inst.get("status", "UNKNOWN")
        ok, why = trading_day(today)
        if status in ("RUNNING", "STAGING", "PROVISIONING"):
            if stay_on():
                telegram(f"🟡 {now:%H:%M}: VM still {status} because the stay-on marker is set (billing continues).\n"
                         f"When done: gcloud storage rm gs://{BUCKET}/control/no-auto-stop\nthen: {cmd('stop')}")
                results.append("running, stay-on")
            else:
                telegram(f"🚨 {now:%H:%M}: VM still {status} ({why}) after the day end: billing continues.\n"
                         f"Stop it: {cmd('stop')}")
                results.append(f"alerted {status}")
        elif status in ("STOPPING", "SUSPENDING"):
            telegram(f"⏳ {now:%H:%M}: VM still {status.lower()}; check again shortly.")
            results.append(status.lower())
        elif ok and CONFIRM_SUCCESS:
            if on_date(inst.get("lastStopTimestamp"), today):
                ledger = "✅" if gcs_list(f"ledger/{today:%Y-%m-%d}/") else "❌"
                backup = "✅" if gcs_list(f"backups/{today:%Y-%m-%d}/") else "❌"
                telegram(f"✅ Day closed {today:%a %d %b}: VM stopped at {hm(inst.get('lastStopTimestamp'))}. "
                         f"Ledger {ledger} · backup {backup} in the bucket.")
            else:
                telegram(f"⚠️ VM is stopped but did not run today ({today}), a trading day.")
            results.append("stopped")
        else:
            results.append(f"{status} ({why})")
    except Exception as exc:  # noqa: BLE001 - the weekly part must still run
        results.append(f"error {exc!r}")
        try:
            telegram(f"⚠️ Evening VM check failed: {exc}")
        except Exception:  # noqa: BLE001
            pass

    if now.strftime("%a") == BILLING_WEEKDAY:
        results.append(holiday_files())
        results.append(billing())
    return "; ".join(results)


def holiday_files() -> str:
    today = datetime.now(TZ).date()
    missing = [y for y in ([today.year] + ([today.year + 1] if today.month == 12 else []))
               if holidays(y) is None]
    if missing:
        telegram("📅 NSE holiday file missing for " + ", ".join(map(str, missing)) + ".\n"
                 "Without it the VM treats every weekday as a trading day. Upload the CSV from NSE:\n"
                 f"gcloud storage cp NSE_holidays_{missing[0]}.csv gs://{BUCKET}/{HOLIDAY_PREFIX}")
        return f"holiday files missing {missing}"
    return "holiday files ok"


def billing() -> str:
    if not BUDGET_SUB:
        return "billing: disabled"
    url = f"https://pubsub.googleapis.com/v1/{BUDGET_SUB}"
    newest, ack_ids = None, []
    for _ in range(10):
        res = _gcp("POST", f"{url}:pull", {"maxMessages": 1000}) or {}
        msgs = res.get("receivedMessages", [])
        if not msgs:
            break
        for m in msgs:
            ack_ids.append(m["ackId"])
            pub = m["message"].get("publishTime", "")
            if newest is None or pub > newest[0]:
                try:
                    newest = (pub, json.loads(base64.b64decode(m["message"].get("data", "")).decode()))
                except Exception:  # noqa: BLE001
                    continue
    now = datetime.now(TZ)
    if newest is None:
        telegram(f"💸 Weekly GCP cost {now:%d %b}: no budget update this week (billing data can lag).")
        return "billing: no data"
    d = newest[1]
    cur = d.get("currencyCode", BUDGET_CURRENCY)
    cost = float(d.get("costAmount", 0))
    ref = float(d.get("budgetAmount", BUDGET_AMOUNT) or BUDGET_AMOUNT)
    pct = f" ({cost / ref * 100:.0f}% of {money(ref, cur)})" if ref else ""
    projected = cost / now.day * calendar.monthrange(now.year, now.month)[1]
    telegram(f"💸 Weekly GCP cost {now:%d %b %Y}\n"
             f"Month to date: {money(cost, cur)}{pct}\n"
             f"Projected month: ~{money(projected, cur)}\n"
             "Excludes GST; billing data lags a few hours.")
    for i in range(0, len(ack_ids), 1000):  # ack only after the message went out
        _gcp("POST", f"{url}:acknowledge", {"ackIds": ack_ids[i:i + 1000]})
    return f"billing: sent {cost} {cur}"


ACTIONS = {"morning": morning, "ready": ready, "evening": evening, "billing": billing,
           "holidays": holiday_files}


@functions_framework.http
def handler(request):
    body = request.get_json(silent=True) or {}
    action = body.get("action") or request.args.get("action")
    fn = ACTIONS.get(action)
    if fn is None:
        return (f"unknown action {action!r}", 400)
    try:
        result = fn()
        print(json.dumps({"action": action, "result": result}))
        return (result, 200)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"action": action, "error": repr(exc)}))
        return (f"error: {exc}", 500)
