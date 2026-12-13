"""Off-VM monitor for the paper-trading VM: Cloud Function (gen2, HTTP), called by Cloud Scheduler.
One zip, two functions: entry point `handler` (this monitor) and `webhook` (the control bot, bot.py).

The VM reports on itself (VM up, pipeline, pre-market READY, watchdog, day-end, VM stopping). This
function covers what the VM cannot say: that it did not start, went silent, or did not stop. It reads
the VM's state from the Compute API, the status objects the VM writes to gs://<data bucket>/status/<date>/,
and the control bot's metadata (why the VM was stopped, maintenance sessions), so it stays quiet when you
stopped the VM on purpose. Alerts come from the tradelog bot.

    {"action": "morning"}  07:20 Mon-Fri  trading day: VM RUNNING and its boot report written?
                                         (quiet if you stopped it today with /stop or /autostop)
                                         holiday: VM must be off (unless maintenance or the stay-on marker)
    {"action": "ready"}    09:25 Mon-Fri  trading day: did the VM send its pre-market report?
    {"action": "evening"}  18:00 daily    VM stopped? Trading day: one-line "day closed". A running maintenance
                                         session or stay-on marker gets a reminder, anything else an alert.
                                         Fridays: holiday-file check and the weekly GCP cost.
    {"action": "billing"} / {"action": "holidays"}   manual tests
    {"action": "set_webhook"}  once after apply (and after changing control-bot-token): register the bot
"""
from __future__ import annotations

import base64
import calendar
import json
import os

import functions_framework

import bot
import common as c
import rules

CONFIRM_SUCCESS = os.environ.get("CONFIRM_SUCCESS", "true").lower() == "true"
BUDGET_SUB = os.environ.get("BUDGET_SUB", "")
BUDGET_AMOUNT = float(os.environ.get("BUDGET_AMOUNT", "0") or 0)
BUDGET_CURRENCY = os.environ.get("BUDGET_CURRENCY", "INR")
BILLING_WEEKDAY = os.environ.get("BILLING_WEEKDAY", "Fri")[:3].title()
BOT_URL = os.environ.get("BOT_URL", "")


def cmd(verb: str) -> str:
    return f"gcloud compute instances {verb} {c.INSTANCE} --zone {c.ZONE} --project {c.PROJECT}"


def stay_on() -> bool:
    return c.gcs_read("control/no-auto-stop") is not None


def status_obj(d, name: str) -> str | None:
    return c.gcs_read(f"status/{d:%Y-%m-%d}/{name}")


def money(x: float, cur: str) -> str:
    return {"INR": "₹", "USD": "$", "EUR": "€"}.get(cur, cur + " ") + f"{x:,.2f}"


def _on_purpose(inst: dict, today) -> str | None:
    """Reason when the VM was stopped today by /stop, /autostop or a maintenance auto-stop."""
    return c.stop_reason(inst) if inst.get("status") == "TERMINATED" and c.stopped_on(inst, today) else None


# ------------------------------------------------------------------ actions --
def morning() -> str:
    now, cfg = c.now(), c.cfg()
    today = now.date()
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")

    if not rules.is_trading_day(today, cfg):
        label = rules.day_label(today, cfg)
        if status != "RUNNING":
            return f"{label}: {status}"
        if fs := c.force_active(inst, now, cfg):
            return f"{label}: maintenance until {rules.fmt_hm(fs['stop'])}"
        if stay_on():
            return f"{label}: running, stay-on marker"
        c.alert(f"🚨 {today} is not a trading day ({label}) but the VM is RUNNING (billing).\n"
                f"It should have powered itself off. Stop it: /stop (control bot) or\n{cmd('stop')}")
        return f"{label}: alerted RUNNING"

    if status != "RUNNING":
        if why := _on_purpose(inst, today):
            return f"ok: stopped today by {why}"
        c.alert(f"🚨 VM NOT running at {now:%H:%M} on a trading day ({today}).\n"
                f"Status: {status} · last start {c.local_hm(inst.get('lastStartTimestamp'))}\n"
                f"No pipeline, no paper trading until it runs. Start it: /start (control bot) or\n{cmd('start')}")
        return f"alerted {status}"
    if status_obj(today, "boot") is None:
        c.alert(f"⚠️ VM is RUNNING (since {c.local_hm(inst.get('lastStartTimestamp'))}) but sent no boot report "
                f"by {now:%H:%M}.\nThe startup script may be stuck or failed. Check:\n"
                f"gcloud compute ssh {c.INSTANCE} --zone {c.ZONE} --project {c.PROJECT} --tunnel-through-iap "
                "--command 'sudo journalctl -u google-startup-scripts -b | tail -50'")
        return "running, no boot report"
    return "ok"


def ready() -> str:
    now, cfg = c.now(), c.cfg()
    today = now.date()
    if not rules.is_trading_day(today, cfg):
        return f"not trading ({rules.day_label(today, cfg)})"
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")
    if status != "RUNNING":
        if why := _on_purpose(inst, today):
            return f"ok: stopped today by {why}"
        c.alert(f"🚨 {now:%H:%M}: market opens at 09:15 and the VM is {status}.\n"
                f"Start it: /start (control bot) or\n{cmd('start')}")
        return f"alerted {status}"
    if status_obj(today, "ready") is None:
        c.alert(f"🚨 {now:%H:%M}: no pre-market report from the VM today.\n"
                "tradelog or the VM scripts may be down: the paper executor may not be running.\n"
                "Check: /status (control bot). On the VM: sudo stack ps")
        return "no ready report"
    return "ok"


def evening() -> str:
    now, cfg = c.now(), c.cfg()
    today = now.date()
    results = []
    try:
        inst = c.instance()
        status = inst.get("status", "UNKNOWN")
        trading = rules.is_trading_day(today, cfg)
        label = rules.day_label(today, cfg)
        if status in ("RUNNING", "STAGING", "PROVISIONING"):
            if fs := c.force_active(inst, now, cfg):
                c.alert(f"🛠️ {now:%H:%M}: maintenance session still running, auto-stop at "
                        f"{rules.fmt_when(fs['stop'], now)}. /stop (control bot) when done.")
                results.append("maintenance")
            elif stay_on():
                c.alert(f"🟡 {now:%H:%M}: VM still {status} because the stay-on marker is set (billing continues).\n"
                        f"When done: gcloud storage rm gs://{c.BUCKET}/control/no-auto-stop\nthen /stop (control bot).")
                results.append("running, stay-on")
            else:
                c.alert(f"🚨 {now:%H:%M}: VM still {status} ({label}) after the day end: billing continues.\n"
                        f"Stop it: /stop (control bot) or {cmd('stop')}")
                results.append(f"alerted {status}")
        elif status in ("STOPPING", "SUSPENDING"):
            c.alert(f"⏳ {now:%H:%M}: VM still {status.lower()}; check again shortly.")
            results.append(status.lower())
        elif trading and CONFIRM_SUCCESS:
            if c.stopped_on(inst, today):
                why = c.stop_reason(inst)
                ledger = "✅" if c.gcs_list(f"ledger/{today:%Y-%m-%d}/") else "❌"
                backup = "✅" if c.gcs_list(f"backups/{today:%Y-%m-%d}/") else "❌"
                c.alert(f"✅ Day closed {today:%a %d %b}: VM stopped at {c.local_hm(inst.get('lastStopTimestamp'))}"
                        f"{f' ({why})' if why else ''}. Ledger {ledger} · backup {backup} in the bucket.")
            else:
                c.alert(f"⚠️ VM is stopped but did not run today ({today}), a trading day.")
            results.append("stopped")
        else:
            results.append(f"{status} ({label})")
    except Exception as exc:  # noqa: BLE001 - the weekly part must still run
        results.append(f"error {exc!r}")
        try:
            c.alert(f"⚠️ Evening VM check failed: {exc}")
        except Exception:  # noqa: BLE001
            pass

    if now.strftime("%a") == BILLING_WEEKDAY:
        results.append(holiday_files())
        results.append(billing())
    return "; ".join(results)


def holiday_files() -> str:
    today, cfg = c.now().date(), c.cfg()
    missing = [y for y in ([today.year] + ([today.year + 1] if today.month == 12 else []))
               if rules.holidays_missing_for(y, cfg)]
    if missing:
        c.alert("📅 NSE holiday file missing for " + ", ".join(map(str, missing)) + ".\n"
                "Without it the VM treats every weekday as a trading day. Upload the CSV from NSE:\n"
                f"gcloud storage cp NSE_holidays_{missing[0]}.csv gs://{c.BUCKET}/{c.HOLIDAY_PREFIX}")
        return f"holiday files missing {missing}"
    return "holiday files ok"


def billing() -> str:
    if not BUDGET_SUB:
        return "billing: disabled"
    url = f"https://pubsub.googleapis.com/v1/{BUDGET_SUB}"
    newest, ack_ids = None, []
    for _ in range(10):
        msgs = (c.gcp("POST", f"{url}:pull", {"maxMessages": 1000}) or {}).get("receivedMessages", [])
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
    now = c.now()
    if newest is None:
        c.alert(f"💸 Weekly GCP cost {now:%d %b}: no budget update this week (billing data can lag).")
        return "billing: no data"
    d = newest[1]
    cur = d.get("currencyCode", BUDGET_CURRENCY)
    cost = float(d.get("costAmount", 0))
    ref = float(d.get("budgetAmount", BUDGET_AMOUNT) or BUDGET_AMOUNT)
    pct = f" ({cost / ref * 100:.0f}% of {money(ref, cur)})" if ref else ""
    projected = cost / now.day * calendar.monthrange(now.year, now.month)[1]
    c.alert(f"💸 Weekly GCP cost {now:%d %b %Y}\nMonth to date: {money(cost, cur)}{pct}\n"
            f"Projected month: ~{money(projected, cur)}\nExcludes GST; billing data lags a few hours.")
    for i in range(0, len(ack_ids), 1000):  # ack only after the message went out
        c.gcp("POST", f"{url}:acknowledge", {"ackIds": ack_ids[i:i + 1000]})
    return f"billing: sent {cost} {cur}"


def set_webhook() -> str:
    if not BOT_URL:
        return "BOT_URL not configured"
    return bot.set_webhook(BOT_URL)


ACTIONS = {"morning": morning, "ready": ready, "evening": evening, "billing": billing,
           "holidays": holiday_files, "set_webhook": set_webhook}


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
