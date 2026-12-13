"""Control bot webhook (Cloud Function gen2 "<name>-bot", public URL, secret-token checked).
Ported from infra/function/bot.py and adapted to this stack (tradelog paper executor, day-end job).

Commands (only from the owner's chat, TELEGRAM_CHAT_ID in tradelog-env):

  /start          trading day START_WINDOW_OPEN-15:30: start the VM (it deploys, runs the pipeline if needed)
                  weekend/holiday -> "No market today"; outside the window -> "Market closed"
  /start force    maintenance start (confirm button): skips the holiday gate, auto-stops after FORCE_AUTOSTOP_HOURS
  /stop           the VM agent checks live paper plans and today's ledger first
                  (buttons: run day-end & stop / stop anyway / cancel)
  /autostop HH:MM one-time auto-stop between 09:15 and 15:30 (the agent runs a short day-end first)
  /autostop       current setting + quick buttons      /autostop off   clear it
  /status         VM state, today's progress (boot, pipeline, ready, day-end), auto-stops, and from the VM:
                  logins, Analyzer, live paper plans, executor heartbeat

The bot never talks to tradelog or OpenAlgo itself; anything that needs the VM goes to the VM agent over Pub/Sub.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import time as _time
import traceback
from datetime import datetime

import requests

import common as c
import rules

CMD_TOPIC = os.environ.get("CMD_TOPIC", "")
VM_HOURLY_INR = float(os.environ.get("VM_HOURLY_INR", "8"))
CONFIRM_TTL = 120  # seconds a confirmation button stays valid

COMMANDS = [
    ("start", "Start the VM (trading days); /start force = maintenance"),
    ("stop", "Stop the VM (checks paper plans and the ledger first)"),
    ("autostop", "One-time auto-stop: /autostop 14:25, /autostop off"),
    ("status", "VM, today's progress, logins, paper plans"),
    ("help", "Show the commands"),
]

HELP = ("<b>trade-sniper VM control</b>\n"
        "/start – start the VM (trading days {so}–{mc})\n"
        "/start force – maintenance start (holidays too), auto-stop after {fh:g} h\n"
        "/stop – stop (live paper plans and the ledger are checked first)\n"
        "/autostop 14:25 – one-time auto-stop ({mo}–{mc}); /autostop off\n"
        "/status – VM, today's progress, logins, paper plans\n\n"
        "<i>Trading messages, /calls, /positions, /ledger: the tradelog bot.</i>")

# Today's progress from the status objects the VM writes to the data bucket
PROGRESS = [("boot", "boot"), ("pipeline_ok", "pipeline ✅"), ("pipeline_failed", "pipeline ❌"),
            ("ready", "pre-market check"), ("day_end", "day-end"), ("holiday", "holiday power-off"),
            ("stopping", "stopped")]


def esc(v) -> str:
    return html.escape(str(v), quote=False)


def webhook_secret(bot_token: str) -> str:
    """Derived from the bot token, so no extra secret has to be managed."""
    return hmac.new(bot_token.encode(), b"trade-sniper-control-webhook", hashlib.sha256).hexdigest()


# ----------------------------------------------------------------- helpers --
def _btn(text: str, code: str, ttl: int | float, arg: str = "") -> dict:
    return {"text": text, "callback_data": rules.make_cb(code, _time.time() + ttl, arg)}


def _publish(msg: dict) -> None:
    if not CMD_TOPIC:
        raise RuntimeError("CMD_TOPIC not configured")
    data = base64.b64encode(json.dumps({**msg, "ts": int(_time.time())}).encode()).decode()
    c.gcp("POST", f"https://pubsub.googleapis.com/v1/{CMD_TOPIC}:publish", {"messages": [{"data": data}]})


def _status_word(status: str) -> str:
    return {"RUNNING": "🟢 running", "TERMINATED": "⚫ stopped", "STOPPING": "⏳ stopping",
            "STAGING": "⏳ starting", "PROVISIONING": "⏳ starting",
            "SUSPENDED": "⏸ suspended", "SUSPENDING": "⏳ suspending"}.get(status, status)


def _day_desc(now: datetime, cfg: rules.Config) -> str:
    return f"{now:%a %d %b}, {rules.day_label(now.date(), cfg)}"


def _progress(now: datetime) -> str:
    names = {n.rsplit("/", 1)[-1] for n in c.gcs_list(f"status/{now:%Y-%m-%d}/")}
    done = [label for key, label in PROGRESS if key in names]
    return "Today: " + (" → ".join(done) if done else "nothing yet")


# ---------------------------------------------------------------- commands --
def cmd_help(_arg: str) -> None:
    cfg = c.cfg()
    c.telegram(HELP.format(so=rules.fmt_hm(cfg.start_open), mo=rules.fmt_hm(cfg.market_open),
                           mc=rules.fmt_hm(cfg.market_close), fh=cfg.force_hours))


def cmd_status(_arg: str) -> None:
    now, cfg = c.now(), c.cfg()
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")
    lines = [f"🖥️ <b>VM {esc(c.INSTANCE)}</b>: {_status_word(status)}", _day_desc(now, cfg), _progress(now)]
    if inst.get("lastStartTimestamp"):
        lines.append(f"Last start: {c.parse_ts(inst['lastStartTimestamp']):%a %d %b %H:%M} ({esc(c.start_reason(inst))})")
    if inst.get("lastStopTimestamp"):
        why = c.stop_reason(inst)
        lines.append(f"Last stop: {c.parse_ts(inst['lastStopTimestamp']):%a %d %b %H:%M}" + (f" ({esc(why)})" if why else ""))
    target = c.autostop_target(inst, now)
    lines.append(f"⏱️ Auto-stop: {rules.fmt_when(target, now)}" if target else "⏱️ Auto-stop: none")
    fs = c.force_active(inst, now, cfg)
    if fs and status in ("RUNNING", "STAGING", "PROVISIONING"):
        lines.append(f"🛠️ Maintenance auto-stop: {rules.fmt_when(fs['stop'], now)} (max {rules.fmt_hm(fs['max'])})")
    if status == "RUNNING":
        lines.append(f"Fallback stop: {rules.fmt_when(rules.next_scheduled_stop(now, cfg), now)}")
    if rules.holidays_missing_for(now.year, cfg):
        lines.append(f"⚠️ No NSE holiday file for {now.year}: every weekday counts as a trading day.")
    if status == "RUNNING":
        lines.append("<i>Asking the VM for logins, Analyzer and paper plans…</i>")
    c.telegram("\n".join(lines))
    if status == "RUNNING":
        _publish({"type": "status"})


def cmd_start(arg: str) -> None:
    now, cfg = c.now(), c.cfg()
    force = arg.strip().lower() in ("force", "-f", "--force", "maintenance")
    if arg.strip() and not force:
        c.telegram("Usage: /start   or   /start force")
        return
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")
    if status in ("RUNNING", "STAGING", "PROVISIONING"):
        c.telegram(f"✅ VM is already {_status_word(status)}.")
        return
    if status in ("STOPPING", "SUSPENDING"):
        c.telegram("⏳ VM is still stopping - try again in a minute.")
        return

    if force:
        if rules.force_decision(now, cfg) == "use_start":
            c.telegram("ℹ️ It's a trading day inside the start window - use /start (no maintenance auto-stop needed).")
            return
        stop_at, max_at = rules.force_times(now, cfg)
        hand = rules.force_hands_over(now, stop_at, cfg)
        tail = (f"\nAt {rules.fmt_hm(hand)} the trading day takes over: the maintenance auto-stop is dropped "
                "and the normal day (pipeline, trading, day-end) runs." if hand else "")
        c.telegram(f"⚠️ <b>Start the VM for maintenance?</b> ({_day_desc(now, cfg)})\n"
                   "The holiday power-off is skipped. No paper trading happens outside a trading day.\n"
                   f"It auto-stops at {rules.fmt_when(stop_at, now)} (warning {cfg.warn_minutes} min before, "
                   f"+1 h possible up to {rules.fmt_hm(max_at)}).{tail}",
                   [[_btn("Yes, start", "fs", CONFIRM_TTL), _btn("Cancel", "x", CONFIRM_TTL)]])
        return

    decision = rules.start_decision(now, cfg)
    if decision == "no_market":
        c.telegram(f"🏖️ <b>No market today</b> ({_day_desc(now, cfg)}). VM stays off.\nMaintenance: /start force")
        return
    if decision == "closed":
        c.telegram(f"🔒 <b>Market closed.</b> /start works {rules.fmt_hm(cfg.start_open)}–"
                   f"{rules.fmt_hm(cfg.market_close)} on trading days.\nMaintenance: /start force")
        return
    _do_start("telegram", inst, now)


def _do_start(kind: str, inst: dict, now: datetime, force_state: dict | None = None) -> None:
    changes = {c.MD_START_REASON: f"{kind}@{int(_time.time())}"}
    if force_state is not None:
        changes[c.MD_FORCE] = json.dumps({k: v.isoformat() for k, v in force_state.items()})
    c.md_set(changes)
    c.start_instance()
    msg = "🚀 <b>Starting the VM</b> - the tradelog bot's 'VM up' report follows in ~2-5 min."
    if force_state:
        msg = (f"🛠️ <b>Maintenance start</b> - auto-stop at {rules.fmt_when(force_state['stop'], now)}.\n"
               "The 'VM up' report follows in ~2-5 min.")
    target = c.autostop_target(inst, now)
    if target:
        msg += f"\n⏱️ Auto-stop set: {rules.fmt_when(target, now)}"
    c.telegram(msg)


def cmd_stop(_arg: str) -> None:
    status = c.instance().get("status", "UNKNOWN")
    if status == "TERMINATED":
        c.telegram("⚫ VM is already stopped.")
        return
    if status in ("STOPPING", "SUSPENDING"):
        c.telegram("⏳ VM is already stopping.")
        return
    if status in ("STAGING", "PROVISIONING"):
        c.telegram("⏳ VM is still starting - try /stop again in a minute.")
        return
    _publish({"type": "stop"})
    c.telegram("🔎 Checking paper plans and today's ledger before stopping…")


def _autostop_menu(now: datetime, current: datetime | None, cfg: rules.Config) -> None:
    head = f"⏱️ Auto-stop: <b>{rules.fmt_when(current, now)}</b>" if current else "⏱️ No auto-stop set."
    rows, row = [], []
    for label, target in rules.quick_choices(now, cfg):
        row.append(_btn(label, "as", 900, str(int(target.timestamp()))))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if current:
        rows.append([_btn("Turn off", "ao", 900)])
    c.telegram(f"{head}\nSend <code>/autostop HH:MM</code> for an exact time "
               f"({rules.fmt_hm(cfg.market_open)}–{rules.fmt_hm(cfg.market_close)}, one-time).",
               rows or None)


def cmd_autostop(arg: str) -> None:
    now, cfg = c.now(), c.cfg()
    arg = arg.strip()
    inst = c.instance()
    current = c.autostop_target(inst, now)
    if not arg:
        _autostop_menu(now, current, cfg)
        return
    if arg.lower() in ("off", "cancel", "clear", "none"):
        if c.md_get(inst, c.MD_AUTOSTOP) is None:
            c.telegram("⏱️ No auto-stop was set.")
            return
        c.md_set({c.MD_AUTOSTOP: None})
        c.telegram("⏱️ Auto-stop cleared.")
        return
    t = rules.parse_time(arg)
    if t is None:
        c.telegram(f"⛔ Can't read <code>{esc(arg)}</code>. Use HH:MM, e.g. <code>/autostop 14:25</code>.")
        return
    target, err = rules.resolve_autostop(now, t, cfg)
    if err:
        c.telegram(err)
        return
    _set_autostop(inst, target, now, cfg, replaced=current)


def _set_autostop(inst: dict, target: datetime, now: datetime, cfg: rules.Config,
                  replaced: datetime | None = None) -> None:
    c.md_set({c.MD_AUTOSTOP: target.isoformat()})
    msg = f"⏱️ <b>Auto-stop set: {rules.fmt_when(target, now)}</b> (one-time)."
    if replaced and replaced != target:
        msg += f"\nReplaces {rules.fmt_when(replaced, now)}."
    msg += (f"\nWarning {cfg.warn_minutes} min before. At the time: short day-end (backup, ledger upload), then stop. "
            "Open paper positions are not managed until the VM runs again.")
    if target.date() == now.date() and inst.get("status") != "RUNNING":
        msg += "\nVM is off right now - it applies if the VM runs at that time."
    elif target.date() != now.date():
        msg += "\nToday's session is over / not a trading day, so it applies to that date."
    c.telegram(msg)


# ------------------------------------------------------------------ buttons --
# Button codes (callback_data "code|expiry|arg"):
#   x  cancel / do nothing          fs confirm /start force
#   as quick auto-stop choice       ao turn auto-stop off
#   pp postpone auto-stop 15 min    ac cancel the pending auto-stop
#   fx maintenance +1 h             fc cancel maintenance auto-stop
#   de run day-end & stop           sa stop anyway     sn stop now (with the check)
#   (de/sa/sn are handled by the VM agent)
VM_BUTTONS = {"de", "sa", "sn"}


def on_callback(cq: dict) -> None:
    code, exp, arg = rules.parse_cb(cq.get("data", ""))
    msg = cq.get("message") or {}
    chat, message_id = (msg.get("chat") or {}).get("id"), msg.get("message_id")

    def answer(text: str = "") -> None:
        try:
            c.tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": text[:190]})
        except Exception:  # noqa: BLE001
            pass

    def clear_buttons() -> None:
        if chat and message_id:
            try:
                c.tg("editMessageReplyMarkup", {"chat_id": chat, "message_id": message_id,
                                                "reply_markup": {"inline_keyboard": []}})
            except Exception:  # noqa: BLE001
                pass

    if not code:
        answer()
        return
    if _time.time() > exp:
        answer("This button has expired.")
        clear_buttons()
        return
    answer()
    clear_buttons()
    now, cfg = c.now(), c.cfg()

    if code == "x":
        c.telegram("👍 Cancelled - nothing changed.")
        return

    inst = c.instance()
    status = inst.get("status", "UNKNOWN")

    if code in VM_BUTTONS:
        if status != "RUNNING":
            c.telegram(f"ℹ️ VM is {_status_word(status)} - nothing to do.")
            return
        _publish({"type": "button", "code": code, "arg": arg})
        return

    if code == "fs":  # confirm /start force
        if status in ("RUNNING", "STAGING", "PROVISIONING", "STOPPING"):
            c.telegram(f"ℹ️ VM is {_status_word(status)} - not started again.")
            return
        if rules.force_decision(now, cfg) == "use_start":
            c.telegram("ℹ️ The start window is open now - use /start.")
            return
        stop_at, max_at = rules.force_times(now, cfg)
        _do_start("force", inst, now, {"started": now.replace(second=0, microsecond=0), "stop": stop_at, "max": max_at})
        return

    if code == "as":  # quick auto-stop choice
        try:
            target = datetime.fromtimestamp(int(arg), c.TZ)
        except ValueError:
            return
        again, err = rules.resolve_autostop(now, target.time(), cfg)
        if err or again != target:
            c.telegram(err or "⛔ That choice is no longer valid - send /autostop again.")
            return
        _set_autostop(inst, target, now, cfg, replaced=c.autostop_target(inst, now))
        return

    if code == "ao":
        c.md_set({c.MD_AUTOSTOP: None})
        c.telegram("⏱️ Auto-stop cleared.")
        return

    if code == "pp":  # postpone auto-stop by 15 min
        current = c.autostop_target(inst, now)
        if not current or str(int(current.timestamp())) != arg:
            c.telegram("ℹ️ The auto-stop changed meanwhile - see /status.")
            return
        new = rules.postpone(current, 15, cfg)
        if not new:
            c.telegram(f"⛔ Can't postpone past {rules.fmt_hm(cfg.market_close)}. "
                       "Use 'Cancel auto-stop' to keep the normal day-end.")
            return
        c.md_set({c.MD_AUTOSTOP: new.isoformat()})
        c.telegram(f"⏱️ Auto-stop postponed to <b>{rules.fmt_hm(new)}</b>.")
        return

    if code == "ac":  # cancel the pending auto-stop
        c.md_set({c.MD_AUTOSTOP: None})
        c.telegram("⏱️ Auto-stop cancelled. The normal day-end applies.")
        return

    if code in ("fx", "fc"):  # maintenance session: +1 h / cancel auto-stop
        st = c.force_active(inst, now, cfg)
        if not st or status != "RUNNING":
            c.telegram("ℹ️ No maintenance session is running.")
            return
        if code == "fx":
            new = rules.force_extend(st["stop"], st["max"], 1)
            if not new:
                c.telegram(f"⛔ Maximum reached ({rules.fmt_hm(st['max'])}). /stop when done.")
                return
            st["stop"] = new
            c.md_set({c.MD_FORCE: json.dumps({k: v.isoformat() for k, v in st.items()})})
            c.telegram(f"🛠️ Maintenance auto-stop moved to <b>{rules.fmt_when(new, now)}</b>.")
            return
        c.md_set({c.MD_FORCE: None})
        nxt = rules.next_scheduled_stop(now, cfg)
        hours = (nxt - now).total_seconds() / 3600
        c.telegram(f"🛠️ Maintenance auto-stop cancelled. On a weekday the VM runs until the fallback stop "
                   f"{rules.fmt_when(nxt, now)} (~{hours:.0f} h, ≈ ₹{hours * VM_HOURLY_INR:,.0f}); on a weekend "
                   "until you /stop it.")
        return

    c.telegram("ℹ️ Unknown button.")


# ------------------------------------------------------------------ webhook --
HANDLERS = {"start": cmd_start, "stop": cmd_stop, "status": cmd_status, "autostop": cmd_autostop, "help": cmd_help}


def _allowed(chat: dict) -> bool:
    owner = c.chat_id()
    return bool(owner) and str(chat.get("id")) == str(owner)


def handle_update(update: dict) -> str:
    if "callback_query" in update:
        cq = update["callback_query"]
        if not _allowed(((cq.get("message") or {}).get("chat")) or {}):
            return "ignored: not allowed"
        on_callback(cq)
        return "callback"
    msg = update.get("message") or {}
    if not msg:
        return "ignored: no message"
    if not _allowed(msg.get("chat") or {}):
        return "ignored: not allowed"
    cmd, arg = rules.parse_command(msg.get("text", ""))
    if cmd is None:
        return "ignored: not a command"
    fn = HANDLERS.get(cmd)
    if fn is None:
        cmd_help("")
        return f"unknown command {cmd}"
    fn(arg)
    return f"cmd {cmd}"


def webhook(request):
    token = c.bot_token()
    if not token:
        return ("control bot not configured", 403)
    got = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    if not hmac.compare_digest(got, webhook_secret(token)):
        return ("forbidden", 403)
    update = request.get_json(silent=True) or {}
    try:
        result = handle_update(update)
        print(json.dumps({"update_id": update.get("update_id"), "result": result}))
    except Exception as exc:  # noqa: BLE001 - always 200, or Telegram retries forever
        print(json.dumps({"update_id": update.get("update_id"), "error": repr(exc),
                          "trace": traceback.format_exc()[-1500:]}))
        try:
            detail = exc.response.text[:200] if isinstance(exc, requests.HTTPError) and exc.response is not None else ""
            c.telegram(f"⚠️ Bot error: {esc(exc)} {esc(detail)}")
        except Exception:  # noqa: BLE001
            pass
    return ("ok", 200)


def set_webhook(bot_url: str) -> str:
    """Register the webhook + command menu (run once after apply: monitor action set_webhook)."""
    token = c.secret(c.BOT_SECRET, ttl=0)
    if not token:
        return "control-bot-token has no value yet: add it, then run set_webhook again"
    res = c.tg("setWebhook", {"url": bot_url, "secret_token": webhook_secret(token),
                              "allowed_updates": ["message", "callback_query"], "drop_pending_updates": True})
    c.tg("setMyCommands", {"commands": [{"command": n, "description": d} for n, d in COMMANDS]})
    return f"setWebhook: {res.get('description', res)}"
