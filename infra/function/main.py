"""OpenAlgo monitor + Telegram bot - Cloud Functions (gen2), one source, two entry points.

Entry point `handler` (function "<prefix>-monitor", invoked by Cloud Scheduler):

  {"action": "morning_check"}  09:10
      trading day : alert only if the VM is NOT running (silent after a
                    Telegram /stop or auto-stop earlier today)
      NSE holiday : confirm the holiday shutdown (or alert if still running,
                    unless a /start force maintenance session is active)

  {"action": "evening_check"}  17:40
      trading day : "VM stopped successfully" (if CONFIRM_SUCCESS) or alert
      NSE holiday : alert only if the VM is running
      BILLING_WEEKDAY (default Fri): a SECOND, separate message with the
                    month-to-date GCP cost from the budget Pub/Sub feed

  {"action": "set_webhook"}    once after deploy: register the bot webhook
                               + command menu with Telegram

Entry point `webhook` (function "<prefix>-bot", public, secret-token checked):
  Telegram commands /start /stop /autostop /status - see bot.py.
"""
from __future__ import annotations

import base64
import calendar
import json
import os
from datetime import datetime

import functions_framework

import bot
import common as c

CONFIRM_SUCCESS = os.environ.get("CONFIRM_SUCCESS", "true").lower() == "true"
BUDGET_SUB = os.environ.get("BUDGET_SUB", "")
BUDGET_AMOUNT = float(os.environ.get("BUDGET_AMOUNT", "0") or 0)
BUDGET_CURRENCY = os.environ.get("BUDGET_CURRENCY", "INR")
BILLING_WEEKDAY = os.environ.get("BILLING_WEEKDAY", "Fri")[:3].title()
BOT_URL = os.environ.get("BOT_URL", "")

TZ = c.TZ
HOLIDAYS = c.HOLIDAYS
_telegram = c.telegram
_instance = c.instance
_local_hm = c.local_hm


# ------------------------------------------------------------------ helpers --
def _money(x: float, cur: str) -> str:
    sym = {"INR": "₹", "USD": "$", "EUR": "€"}.get(cur, cur + " ")
    return f"{sym}{x:,.2f}"


def _stopped_today(inst: dict, now: datetime) -> bool:
    d = c.parse_ts(inst.get("lastStopTimestamp"))
    return bool(d and d.date() == now.date())


def _stop_reason(inst: dict) -> str | None:
    """Reason the VM agent recorded for the LAST stop (telegram / auto-stop HH:MM /
    maintenance auto-stop), or None for scheduled/console stops."""
    raw = c.md_get(inst, "oa-stop-reason") or ""
    reason, _, ts = raw.rpartition("@")
    stop = c.parse_ts(inst.get("lastStopTimestamp"))
    try:
        when = datetime.fromtimestamp(int(ts), TZ)
    except ValueError:
        return None
    if reason and stop and abs((stop - when).total_seconds()) <= 900:
        return reason
    return None


def _stop_cmd() -> str:
    return (f"<code>gcloud compute instances stop {c.INSTANCE} --zone {c.ZONE} "
            f"--project {c.PROJECT}</code> or /stop")


def _start_cmd() -> str:
    return (f"<code>gcloud compute instances start {c.INSTANCE} --zone {c.ZONE} "
            f"--project {c.PROJECT}</code> or /start")


# ------------------------------------------------------------------ actions --
def morning_check() -> str:
    now = c.now()
    today = now.strftime("%Y-%m-%d")
    if now.weekday() >= 5:
        return "skip: weekend"
    inst = _instance()
    status = inst.get("status", "UNKNOWN")

    if today in HOLIDAYS:
        if status == "TERMINATED":
            if CONFIRM_SUCCESS:
                _telegram(f"✅ <b>Holiday shutdown confirmed</b> ({today})\n"
                          f"VM stopped at {_local_hm(inst.get('lastStopTimestamp'))}.")
            return "holiday: stopped"
        fs = c.force_active(inst, now)
        if fs and status == "RUNNING":
            return f"holiday: maintenance session until {fs['stop']:%H:%M}"
        _telegram(f"🚨 <b>NSE holiday but VM is {status}</b> ({today}) - billing continues.\n"
                  f"Stop it: {_stop_cmd()}")
        return f"holiday: alerted {status}"

    if status == "RUNNING":
        return "ok: RUNNING"
    reason = _stop_reason(inst) if _stopped_today(inst, now) else None
    if reason and status == "TERMINATED":
        return f"ok: stopped today by {reason}"
    _telegram(f"🚨 <b>VM NOT running</b> at {now:%H:%M} ({today})\n"
              f"Instance <code>{c.INSTANCE}</code> status: <b>{status}</b>\n"
              f"Start it: {_start_cmd()}")
    return f"alerted: {status}"


def evening_check() -> str:
    now = c.now()
    today = now.strftime("%Y-%m-%d")
    if now.weekday() >= 5:
        return "skip: weekend"
    results = []

    # 1) stop status (always its own message)
    try:
        inst = _instance()
        status = inst.get("status", "UNKNOWN")
        holiday = today in HOLIDAYS
        if status == "TERMINATED":
            if not holiday and CONFIRM_SUCCESS:
                if _stopped_today(inst, now):
                    reason = _stop_reason(inst)
                    by = f" ({reason})" if reason else ""
                    _telegram(f"✅ <b>VM stopped successfully</b> at "
                              f"{_local_hm(inst.get('lastStopTimestamp'))}{by} ({today})")
                else:
                    _telegram(f"✅ <b>VM is stopped</b> ({today}) - it did not run today.")
            results.append("stopped")
        elif status in ("STOPPING", "SUSPENDING"):
            _telegram(f"⏳ <b>VM still {status.lower()}</b> at {now:%H:%M} - check again shortly.")
            results.append(status.lower())
        elif status == "RUNNING" and (fs := c.force_active(inst, now)):
            _telegram(f"🛠️ <b>Maintenance session running</b> ({today}) - "
                      f"auto-stop at {fs['stop']:%H:%M}. /stop when done.")
            results.append("maintenance session")
        else:
            reason = "NSE holiday" if holiday else "after the scheduled stop"
            _telegram(f"🚨 <b>VM still {status}</b> {reason} ({now:%H:%M}) - billing continues.\n"
                      f"Stop it: {_stop_cmd()}")
            results.append(f"alerted {status}")
    except Exception as exc:  # noqa: BLE001 - billing below must still run
        results.append(f"stop-check error {exc!r}")
        try:
            _telegram(f"⚠️ Evening VM check failed: {exc}")
        except Exception:  # noqa: BLE001
            pass

    # 2) weekly billing (separate message)
    if now.strftime("%a") == BILLING_WEEKDAY:
        results.append(billing_summary())

    return "; ".join(results)


def billing_summary() -> str:
    if not BUDGET_SUB:
        return "billing: disabled"
    url = f"https://pubsub.googleapis.com/v1/{BUDGET_SUB}"
    newest, ack_ids = None, []
    for _ in range(10):  # drain the backlog (a few messages per day)
        res = c.gcp("POST", f"{url}:pull", {"maxMessages": 1000, "returnImmediately": True})
        msgs = res.get("receivedMessages", [])
        if not msgs:
            break
        for m in msgs:
            ack_ids.append(m["ackId"])
            pub = m["message"].get("publishTime", "")
            if newest is None or pub > newest[0]:
                try:
                    data = json.loads(base64.b64decode(m["message"].get("data", "")).decode())
                except Exception:  # noqa: BLE001
                    continue
                newest = (pub, data)

    now = c.now()
    if newest is None:
        _telegram(f"💸 <b>Weekly GCP billing</b> {now:%d %b %Y}\n"
                  "No budget update received this week (billing data can lag; "
                  "check the Billing console).")
        return "billing: no data"

    _, d = newest
    cur = d.get("currencyCode", BUDGET_CURRENCY)
    cost = float(d.get("costAmount", 0))
    ref = float(d.get("budgetAmount", BUDGET_AMOUNT) or BUDGET_AMOUNT)
    start = d.get("costIntervalStart", "")[:10]
    pct = f" ({cost / ref * 100:.0f}% of {_money(ref, cur)})" if ref else ""
    days_in_month = calendar.monthrange(now.year, now.month)[1]
    projected = cost / now.day * days_in_month
    _telegram(f"💸 <b>Weekly GCP billing</b> {now:%d %b %Y}\n"
              f"Month-to-date (since {start}): <b>{_money(cost, cur)}</b>{pct}\n"
              f"Projected month: ~{_money(projected, cur)}\n"
              f"<i>Excludes GST; billing data lags a few hours.</i>")

    # ack only after the message went out, so a Telegram failure keeps the data
    for i in range(0, len(ack_ids), 1000):
        c.gcp("POST", f"{url}:acknowledge", {"ackIds": ack_ids[i:i + 1000]})
    return f"billing: sent {cost} {cur}"


def set_webhook() -> str:
    if not BOT_URL:
        return "set_webhook: BOT_URL not configured"
    return bot.set_webhook(BOT_URL)


ACTIONS = {
    "morning_check": morning_check,
    "evening_check": evening_check,
    "billing_summary": billing_summary,  # manual test: run on demand
    "set_webhook": set_webhook,          # once after deploy (see README)
}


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


@functions_framework.http
def webhook(request):
    return bot.webhook(request)
