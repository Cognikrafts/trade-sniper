"""Telegram bot webhook (Cloud Function gen2, public URL, secret-token checked).

Commands (only from TELEGRAM_CHAT_ID / TELEGRAM_ALLOWED_USER_IDS):

  /start          trading day 08:00-15:30 only; weekend/holiday -> "No market today",
                  outside the window -> "Market closed"
  /start force    maintenance start (confirm button), auto-stop after FORCE_AUTOSTOP_HOURS
  /stop           VM agent checks open orders first (buttons: cancel stop / cancel
                  orders & stop / stop anyway)
  /autostop HH:MM one-time auto-stop between MARKET_OPEN and MARKET_CLOSE
  /autostop       current setting + quick buttons      /autostop off   clear it
  /status         VM state, pending auto-stops (+ OpenAlgo/Kite/orders from the VM)

The bot never talks to OpenAlgo itself (it only listens on the VM's 127.0.0.1).
Anything that needs the order book goes to the VM agent over Pub/Sub.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import time as _time
import traceback
from datetime import datetime, timedelta

import requests

import common as c
import rules

CMD_TOPIC = os.environ.get("CMD_TOPIC", "")
ALLOWED_USERS = {str(u) for u in json.loads(os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "[]"))}
VM_HOURLY_INR = float(os.environ.get("VM_HOURLY_INR", "1.9"))
CONFIRM_TTL = 120  # seconds a confirmation button stays valid

COMMANDS = [
    ("start", "Start the VM (trading days 08:00-15:30); /start force = maintenance"),
    ("stop", "Stop the VM (checks open orders first)"),
    ("autostop", "One-time auto-stop: /autostop 14:25, /autostop off"),
    ("status", "VM status, auto-stops, OpenAlgo/Kite"),
    ("help", "Show the commands"),
]

HELP = ("<b>trade-sniper VM bot</b>\n"
        "/start – start the VM (trading days {so}–{mc})\n"
        "/start force – maintenance start, auto-stop after {fh:g} h\n"
        "/stop – stop (open orders are listed first)\n"
        "/autostop 14:25 – one-time auto-stop ({mo}–{mc}); /autostop off\n"
        "/status – VM, auto-stops, OpenAlgo/Kite, open orders")


def esc(v) -> str:
    return html.escape(str(v))


def webhook_secret(bot_token: str) -> str:
    """Derived from the bot token, so no extra secret has to be managed."""
    return hmac.new(bot_token.encode(), b"openalgo-telegram-webhook", hashlib.sha256).hexdigest()


# ----------------------------------------------------------------- helpers --
def _btn(text: str, code: str, ttl: int | float, arg: str = "") -> dict:
    return {"text": text, "callback_data": rules.make_cb(code, _time.time() + ttl, arg)}


def _publish(msg: dict) -> None:
    if not CMD_TOPIC:
        raise RuntimeError("CMD_TOPIC not configured")
    import base64
    data = base64.b64encode(json.dumps({**msg, "ts": int(_time.time())}).encode()).decode()
    c.gcp("POST", f"https://pubsub.googleapis.com/v1/{CMD_TOPIC}:publish",
          {"messages": [{"data": data}]})


def _status_word(status: str) -> str:
    return {"RUNNING": "🟢 running", "TERMINATED": "⚫ stopped", "STOPPING": "⏳ stopping",
            "STAGING": "⏳ starting", "PROVISIONING": "⏳ starting",
            "SUSPENDED": "⏸ suspended", "SUSPENDING": "⏳ suspending"}.get(status, status)


def _day_desc(now: datetime) -> str:
    lbl = rules.day_label(now.date(), c.CFG)
    return f"{now:%a %d %b}, {lbl}"


# ---------------------------------------------------------------- commands --
def cmd_help(_arg: str) -> None:
    cfg = c.CFG
    c.telegram(HELP.format(so=rules.fmt_hm(cfg.start_open), mo=rules.fmt_hm(cfg.market_open),
                           mc=rules.fmt_hm(cfg.market_close), fh=cfg.force_hours))


def cmd_status(_arg: str) -> None:
    now = c.now()
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")
    lines = [f"🖥️ <b>VM {esc(c.INSTANCE)}</b>: {_status_word(status)}",
             f"Today: {_day_desc(now)}"]
    if inst.get("lastStartTimestamp"):
        lines.append(f"Last start: {c.parse_ts(inst['lastStartTimestamp']):%a %d %b %H:%M} "
                     f"({esc(c.start_reason(inst))})")
    if inst.get("lastStopTimestamp"):
        lines.append(f"Last stop: {c.parse_ts(inst['lastStopTimestamp']):%a %d %b %H:%M}")

    target = c.autostop_target(inst, now)
    lines.append(f"⏱️ Auto-stop: {rules.fmt_when(target, now)}" if target else "⏱️ Auto-stop: none")
    fs = c.force_active(inst, now)
    if fs and status in ("RUNNING", "STAGING", "PROVISIONING"):
        lines.append(f"🛠️ Maintenance auto-stop: {rules.fmt_when(fs['stop'], now)} "
                     f"(max {rules.fmt_hm(fs['max'])})")
    if status == "RUNNING":
        lines.append(f"Scheduled stop: {rules.fmt_when(rules.next_scheduled_stop(now, c.CFG), now)}")
    if rules.holidays_missing_for(now.year, c.CFG):
        lines.append(f"⚠️ nse_holidays has no dates for {now.year} - "
                     "'No market today' only knows weekends. Update terraform.tfvars.")
    if status == "RUNNING":
        lines.append("<i>Checking OpenAlgo / Kite / open orders on the VM…</i>")
    c.telegram("\n".join(lines))
    if status == "RUNNING":
        _publish({"type": "status"})


def cmd_start(arg: str) -> None:
    now = c.now()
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

    cfg = c.CFG
    if force:
        if rules.force_decision(now, cfg) == "use_start":
            c.telegram("ℹ️ The market window is open - use /start (no maintenance auto-stop needed).")
            return
        stop_at, max_at = rules.force_times(now, cfg)
        hand = rules.force_hands_over(now, stop_at, cfg)
        tail = (f"\nAt {rules.fmt_hm(hand)} the trading day takes over: the maintenance "
                f"auto-stop is dropped and the normal {rules.fmt_hm(cfg.schedule_stop)} stop applies."
                if hand else "")
        c.telegram(f"⚠️ <b>Start the VM outside market hours?</b> ({_day_desc(now)})\n"
                   f"It auto-stops at {rules.fmt_when(stop_at, now)} "
                   f"(warning {cfg.warn_minutes} min before, +1 h possible up to "
                   f"{rules.fmt_hm(max_at)}).{tail}",
                   [[_btn("Yes, start", "fs", CONFIRM_TTL), _btn("Cancel", "x", CONFIRM_TTL)]])
        return

    decision = rules.start_decision(now, cfg)
    if decision == "no_market":
        c.telegram(f"🏖️ <b>No market today</b> ({_day_desc(now)}). VM stays off.\n"
                   "Maintenance: /start force")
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
    msg = "🚀 <b>Starting the VM</b> - the 'VM up' message follows in ~1-3 min."
    if force_state:
        msg = (f"🛠️ <b>Maintenance start</b> - auto-stop at {rules.fmt_when(force_state['stop'], now)}.\n"
               "The 'VM up' message follows in ~1-3 min.")
    target = c.autostop_target(inst, now)
    if target:
        msg += f"\n⏱️ Auto-stop set: {rules.fmt_when(target, now)}"
    c.telegram(msg)


def cmd_stop(arg: str) -> None:
    inst = c.instance()
    status = inst.get("status", "UNKNOWN")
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
    c.telegram("🔎 Checking open orders before stopping…")


def _autostop_menu(now: datetime, current: datetime | None) -> None:
    cfg = c.CFG
    head = (f"⏱️ Auto-stop: <b>{rules.fmt_when(current, now)}</b>" if current
            else "⏱️ No auto-stop set.")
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
    now = c.now()
    arg = arg.strip()
    inst = c.instance()
    current = c.autostop_target(inst, now)
    if not arg:
        _autostop_menu(now, current)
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
    target, err = rules.resolve_autostop(now, t, c.CFG)
    if err:
        c.telegram(err)
        return
    _set_autostop(inst, target, now, replaced=current)


def _set_autostop(inst: dict, target: datetime, now: datetime, replaced: datetime | None = None) -> None:
    c.md_set({c.MD_AUTOSTOP: target.isoformat()})
    msg = f"⏱️ <b>Auto-stop set: {rules.fmt_when(target, now)}</b> (one-time)."
    if replaced and replaced != target:
        msg += f"\nReplaces {rules.fmt_when(replaced, now)}."
    msg += f"\nWarning {c.CFG.warn_minutes} min before; open orders stay at the broker."
    status = inst.get("status")
    if target.date() == now.date() and status != "RUNNING":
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
#   co cancel open orders & stop    sa stop anyway   sn stop now (order check)
#   (co/sa/sn are handled by the VM agent: they need the order book)
VM_BUTTONS = {"co", "sa", "sn"}


def on_callback(cq: dict) -> None:
    code, exp, arg = rules.parse_cb(cq.get("data", ""))
    msg = cq.get("message") or {}
    chat_id, message_id = (msg.get("chat") or {}).get("id"), msg.get("message_id")

    def answer(text: str = "") -> None:
        try:
            c.tg("answerCallbackQuery", {"callback_query_id": cq["id"], "text": text[:190]})
        except Exception:  # noqa: BLE001
            pass

    def clear_buttons() -> None:
        if chat_id and message_id:
            try:
                c.tg("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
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
    now = c.now()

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
        if rules.force_decision(now, c.CFG) == "use_start":
            c.telegram("ℹ️ The market window is open now - use /start.")
            return
        stop_at, max_at = rules.force_times(now, c.CFG)
        _do_start("force", inst, now, {"started": now.replace(second=0, microsecond=0),
                                       "stop": stop_at, "max": max_at})
        return

    if code == "as":  # quick auto-stop choice
        try:
            target = datetime.fromtimestamp(int(arg), c.TZ)
        except ValueError:
            return
        again, err = rules.resolve_autostop(now, target.time(), c.CFG)
        if err or again != target:
            c.telegram(err or "⛔ That choice is no longer valid - send /autostop again.")
            return
        _set_autostop(inst, target, now, replaced=c.autostop_target(inst, now))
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
        new = rules.postpone(current, 15, c.CFG)
        if not new:
            c.telegram(f"⛔ Can't postpone past {rules.fmt_hm(c.CFG.market_close)}. "
                       "Use 'Cancel auto-stop' to keep the VM until the scheduled stop.")
            return
        c.md_set({c.MD_AUTOSTOP: new.isoformat()})
        c.telegram(f"⏱️ Auto-stop postponed to <b>{rules.fmt_hm(new)}</b>.")
        return

    if code == "ac":  # cancel the pending auto-stop
        c.md_set({c.MD_AUTOSTOP: None})
        c.telegram(f"⏱️ Auto-stop cancelled. The VM runs until the scheduled stop "
                   f"({rules.fmt_when(rules.next_scheduled_stop(now, c.CFG), now)}).")
        return

    if code in ("fx", "fc"):  # maintenance session: +1 h / cancel auto-stop
        st = c.force_active(inst, now)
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
        nxt = rules.next_scheduled_stop(now, c.CFG)
        hours = (nxt - now).total_seconds() / 3600
        c.telegram(f"🛠️ Maintenance auto-stop cancelled. The VM now runs until the scheduled stop "
                   f"{rules.fmt_when(nxt, now)} (~{hours:.0f} h, ≈ ₹{hours * VM_HOURLY_INR:,.0f}). "
                   "Use /stop when done.")
        return

    c.telegram("ℹ️ Unknown button.")


# ------------------------------------------------------------------ webhook --
HANDLERS = {"start": cmd_start, "stop": cmd_stop, "status": cmd_status,
            "autostop": cmd_autostop, "help": cmd_help}


def _allowed(chat: dict, user: dict) -> bool:
    if str(chat.get("id")) != str(c.CHAT_ID):
        return False
    return not ALLOWED_USERS or str(user.get("id")) in ALLOWED_USERS


def handle_update(update: dict) -> str:
    if "callback_query" in update:
        cq = update["callback_query"]
        chat = ((cq.get("message") or {}).get("chat")) or {}
        if not _allowed(chat, cq.get("from") or {}):
            return "ignored: not allowed"
        on_callback(cq)
        return "callback"
    msg = update.get("message") or {}
    if not msg:
        return "ignored: no message"
    if not _allowed(msg.get("chat") or {}, msg.get("from") or {}):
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
    token = c.secret(c.TG_SECRET)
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
    """Register the webhook + command menu (called through the monitor function)."""
    token = c.secret(c.TG_SECRET, ttl=0)
    res = c.tg("setWebhook", {"url": bot_url, "secret_token": webhook_secret(token),
                              "allowed_updates": ["message", "callback_query"],
                              "drop_pending_updates": True})
    c.tg("setMyCommands", {"commands": [{"command": n, "description": d} for n, d in COMMANDS]})
    return f"setWebhook: {res.get('description', res)}"
