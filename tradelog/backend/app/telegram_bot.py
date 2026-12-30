"""Telegram bot: Kite login from anywhere, and trade reports.

Uses long polling (getUpdates), so no public URL or webhook is needed: the backend
only makes outgoing HTTPS calls to api.telegram.org.

Kite login from outside your network
  1. /login (or the morning reminder) sends you the Kite login link.
  2. Log in on kite.zerodha.com. Kite redirects to <PUBLIC_BASE_URL>/api/kite/callback.
     - If your phone can reach the app (home Wi-Fi / Tailscale) you're done.
     - If not, the page fails to load, but the address bar holds `request_token=...`.
       Copy that whole address (or just the token) and send it to the bot.
  3. The bot exchanges the token (with your API secret, server-side) and runs a sync.
Request tokens are single-use and expire within minutes, so paste it straight away.

Paper trading (OpenAlgo sandbox)
  The morning reminder also links the OpenAlgo login (a second, paid Kite Connect app; open it
  on your phone over Tailscale). /calls lists today's paper calls; a CSV sent as a document is
  read as external calls and needs your Approve / Reject (inline buttons).

Only TELEGRAM_CHAT_ID may use the bot. If it's empty, the bot answers /start with
the sender's chat id so you can fill it in, and does nothing else.
"""
import logging
import os
import re
import threading
import time

import requests

from . import kite_service
from .config import settings
from .db import SessionLocal
from .timeutil import now_ist

log = logging.getLogger("telegram")
API = "https://api.telegram.org/bot{token}/{method}"
MAX_LEN = 4000  # Telegram limit is 4096 characters per message

_TOKEN_RE = re.compile(r"request_token=([A-Za-z0-9]+)")
_BARE_TOKEN_RE = re.compile(r"^[A-Za-z0-9]{20,64}$")

HELP = (
    "<b>TradeLog bot</b>\n"
    "/login – Kite login link (paste the address you land on if the page doesn't open)\n"
    "/status – Kite connection and last sync\n"
    "/sync – sync trades from Kite now\n"
    "/today – today's report\n"
    "/week – this week's summary\n"
    "\n<b>Paper trading</b>\n"
    "/calls – today's paper calls\n"
    "/positions – open paper positions\n"
    "/ledger – today's ledger (CSV)\n"
    "/paperweek – paper trading this week\n"
    "/external – external calls: format and files\n"
    "/approve N · /reject N – decide on external file N\n"
    "Send a CSV (symbol, close, entry, max_buy, sl, t1, t2) to add external calls\n"
    "\n<b>Dividend buyer</b>\n"
    "/buyer – money, holdings and today's state\n"
    "/pause · /resume – stop or restart its buying\n"
    "/addmoney 5000 – add free Kite cash for its buying\n"
    "/help – this message"
)

_stop = threading.Event()
_thread: threading.Thread | None = None


def enabled() -> bool:
    return bool(settings.telegram_bot_token)


def can_send() -> bool:
    return enabled() and bool(settings.telegram_chat_id)


def _call(method: str, timeout: float = 15, **params):
    r = requests.post(API.format(token=settings.telegram_bot_token, method=method),
                      json=params, timeout=timeout)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram {method}: {data.get('description', r.status_code)}")
    return data["result"]


def _chunks(text: str) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_LEN and cur:
            out.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    return out + ([cur] if cur else [])


def send(text: str, chat_id: str | None = None, reply_markup: dict | None = None):
    """Send an HTML message. Returns the last message id (truthy), or False (and logs) instead of raising.
    reply_markup (inline buttons) goes on the last chunk."""
    chat = chat_id or settings.telegram_chat_id
    if not enabled() or not chat:
        return False
    try:
        parts, mid = _chunks(text), None
        for i, part in enumerate(parts):
            extra = {"reply_markup": reply_markup} if reply_markup and i == len(parts) - 1 else {}
            res = _call("sendMessage", chat_id=chat, text=part, parse_mode="HTML",
                        disable_web_page_preview=True, **extra)
            mid = res.get("message_id") if isinstance(res, dict) else mid
        return mid or True
    except Exception as e:
        log.warning("send failed: %s", e)
        return False


def send_document(path: str, caption: str = "") -> bool:
    if not can_send() or not os.path.exists(path):
        return False
    try:
        with open(path, "rb") as f:
            r = requests.post(API.format(token=settings.telegram_bot_token, method="sendDocument"),
                              data={"chat_id": settings.telegram_chat_id, "caption": caption[:1000]},
                              files={"document": (os.path.basename(path), f)}, timeout=60)
        return bool(r.json().get("ok"))
    except Exception as e:
        log.warning("sendDocument failed: %s", e)
        return False


def download_file(file_id: str) -> bytes:
    info = _call("getFile", file_id=file_id)
    url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}/{info['file_path']}"
    r = requests.get(url, timeout=60)
    r.raise_for_status()
    return r.content


# ------------------------------------------------------------------ commands

def extract_request_token(text: str) -> str | None:
    m = _TOKEN_RE.search(text)
    if m:
        return m.group(1)
    t = text.strip()
    return t if _BARE_TOKEN_RE.match(t) else None


def login_message() -> str:
    try:
        url = kite_service.login_url()
    except RuntimeError as e:
        return f"Can't build the login link: {e}"
    return (f"🔑 <a href=\"{url}\">Log in to Kite</a>\n\n"
            "If the page after login doesn't open (you're away from home), copy the whole address "
            "from the browser bar – it contains <code>request_token=…</code> – and send it here "
            "within a couple of minutes.")


def openalgo_login_message() -> str:
    if not settings.openalgo_ui_url:
        return "OpenAlgo login: set OPENALGO_UI_URL to get a link here."
    return (f"🧪 <a href=\"{settings.openalgo_ui_url}\">Open OpenAlgo</a> (phone on Tailscale) → "
            "log in → <b>Broker login (Zerodha)</b>. This is the paid Kite Connect app used for paper-trading prices.")


def openalgo_ok() -> bool | None:
    from . import openalgo_client
    if not openalgo_client.enabled():
        return None
    return openalgo_client.OpenAlgo().broker_connected()


def status_message(db) -> str:
    from .models import SyncLog
    s = kite_service.current_session(db)
    last = db.query(SyncLog).order_by(SyncLog.id.desc()).first()
    lines = [f"Kite: connected as {s.user_id}, valid until "
             f"{kite_service.token_expiry(s.login_at):%d %b %H:%M}" if s else "Kite: not connected. Send /login"]
    if last:
        lines.append(f"Last sync: {last.run_at:%d %b %H:%M} · {last.kind} · {last.status}")
    ok = openalgo_ok()
    if ok is not None:
        lines.append("OpenAlgo (paper): broker connected ✅" if ok else "OpenAlgo (paper): <b>not connected</b> – see /login")
    return "\n".join(lines)


def _sync_text(db) -> str:
    from .sync import sync_kite
    try:
        r = sync_kite(db)
        return "Synced: " + ", ".join(f"{k} {v}" for k, v in r.items() if isinstance(v, (int, float)))
    except kite_service.NotConnected:
        return "Kite is not connected. Send /login"
    except Exception as e:
        return f"Sync failed: {e}"


def handle_text(text: str) -> str:
    """Answer one message from the owner's chat. Returns the reply (HTML)."""
    from . import reports
    cmd = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
    db = SessionLocal()
    try:
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/login":
            return login_message() + ("\n\n" + openalgo_login_message() if openalgo_ok() is not None else "")
        if cmd == "/status":
            return status_message(db)
        if cmd == "/sync":
            return _sync_text(db)
        if cmd == "/today":
            return reports.daily_report(db)
        if cmd == "/week":
            return reports.weekly_report(db)
        if cmd == "/calls":
            from . import paper
            return paper.calls_message(db)
        if cmd == "/positions":
            return reports.paper_daily_report(db)
        if cmd == "/paperweek":
            return reports.paper_weekly_report(db)
        if cmd == "/ledger":
            return _send_ledger(db)
        if cmd == "/external":
            from . import external_calls
            return external_calls.status_message(db)
        if cmd in ("/approve", "/reject"):
            from . import external_calls
            parts = text.split()
            if len(parts) < 2 or not parts[1].lstrip("#").isdigit():
                return f"Use {cmd} &lt;file number&gt;, e.g. {cmd} 3"
            msg = external_calls.decide(db, int(parts[1].lstrip("#")), cmd == "/approve")
            return msg
        if cmd in ("/buyer", "/pause", "/resume", "/resolve", "/addmoney"):
            from . import accumulator as ac
            now = now_ist()
            if cmd == "/addmoney":
                return ac.add_money_text(db, text.split()[1:], now)
            return (ac.status_message(db, now) if cmd == "/buyer" else ac.resolve(db, text.split()[1:], now) if cmd == "/resolve"
                    else ac.pause(db, cmd == "/pause", now))
        token = extract_request_token(text)
        if token:
            try:
                s = kite_service.complete_login(db, token)
            except Exception as e:
                return (f"Kite login failed ({type(e).__name__}). The token may be used or expired – "
                        "send /login and try again.")
            return f"✅ Kite connected as {s.user_id}.\n{_sync_text(db)}"
        return "I didn't understand that.\n\n" + HELP
    finally:
        db.close()


def _send_ledger(db) -> str:
    from . import ledger
    s = ledger.write_ledger(db, _client_or_none())
    path = os.path.join(s["folder"], "ledger.csv")
    send_document(path, f"Paper ledger {s['day']}")
    return f"Ledger written: {s['folder']} (open {s['open']}, waiting {s['pending']})"


def _client_or_none():
    from . import openalgo_client
    return openalgo_client.OpenAlgo() if openalgo_client.enabled() else None


def handle_callback(cq: dict) -> None:
    """Inline button press (external-calls approval)."""
    chat = str(((cq.get("message") or {}).get("chat") or {}).get("id", ""))
    if not settings.telegram_chat_id or chat != str(settings.telegram_chat_id):
        log.warning("ignored button from chat %s", chat)
        return
    data = cq.get("data") or ""
    reply = "Unknown button."
    m = re.match(r"^ext:(approve|reject):(\d+)$", data)
    if m:
        from . import external_calls
        db = SessionLocal()
        try:
            reply = external_calls.decide(db, int(m.group(2)), m.group(1) == "approve")
        finally:
            db.close()
    try:
        _call("answerCallbackQuery", callback_query_id=cq["id"], text=re.sub("<[^>]+>", "", reply)[:190])
        msg = cq["message"]
        _call("editMessageText", chat_id=msg["chat"]["id"], message_id=msg["message_id"], parse_mode="HTML",
              text=(msg.get("text") or "")[:3500].replace("&", "&amp;").replace("<", "&lt;") + "\n\n" + reply)
    except Exception as e:
        log.warning("callback reply failed: %s", e)
        send(reply)


def handle_document(msg: dict) -> None:
    from . import external_calls
    doc = msg["document"]
    name = doc.get("file_name") or "external.csv"
    if not name.lower().endswith(".csv"):
        send("Only CSV files are read here (columns: symbol, close, entry, max_buy, sl, t1, t2).")
        return
    if (doc.get("file_size") or 0) > external_calls.MAX_BYTES:
        send("That file is too large for an external-calls list.")
        return
    db = SessionLocal()
    try:
        f = external_calls.ingest(db, download_file(doc["file_id"]), name, "telegram")
        announce_external(db, f)
    except Exception as e:
        send(f"Could not read {name}: {e}")
    finally:
        db.close()


def announce_external(db, f) -> None:
    from . import external_calls
    mid = send(external_calls.approval_message(db, f), reply_markup=external_calls.buttons(f))
    if isinstance(mid, int):
        f.telegram_message_id = mid
        db.commit()


def handle_update(upd: dict, stale_after: int | None = None) -> None:
    if upd.get("callback_query"):
        handle_callback(upd["callback_query"])
        return
    msg = upd.get("message") or upd.get("edited_message")
    if not msg:
        return
    chat = str(msg["chat"]["id"])
    if "document" in msg:
        if settings.telegram_chat_id and chat == str(settings.telegram_chat_id):
            handle_document(msg)
        return
    if "text" not in msg:
        return
    if stale_after and time.time() - msg.get("date", time.time()) > stale_after:
        return  # sent while the app was off: login tokens are long dead, commands are stale
    if not settings.telegram_chat_id:
        if msg["text"].strip().startswith("/start"):
            send(f"Your chat id is <code>{chat}</code>.\nPut it in TELEGRAM_CHAT_ID in .env and restart the app.",
                 chat_id=chat)
        return
    if chat != str(settings.telegram_chat_id):
        log.warning("ignored message from chat %s", chat)
        return
    send(handle_text(msg["text"]))


# ------------------------------------------------------------------ polling

def _poll():
    offset = None
    while not _stop.is_set():
        try:
            for upd in _get_updates(offset):
                offset = upd["update_id"] + 1
                try:
                    # messages waiting from while the VM was off: CSVs and buttons still count,
                    # text older than 5 minutes is dropped
                    handle_update(upd, stale_after=300)
                except Exception as e:
                    log.warning("handling update failed: %s", e)
        except Exception as e:
            log.warning("polling error: %s", e)
            _stop.wait(10)


def _get_updates(offset):
    params = {"timeout": 30, "allowed_updates": ["message", "edited_message", "callback_query"]}
    if offset is not None:
        params["offset"] = offset
    r = requests.post(API.format(token=settings.telegram_bot_token, method="getUpdates"),
                      json=params, timeout=40)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", r.status_code))
    return data["result"]


def start():
    global _thread
    if not enabled() or _thread:
        return
    _stop.clear()
    _thread = threading.Thread(target=_poll, name="telegram-poll", daemon=True)
    _thread.start()
    log.info("Telegram bot polling started%s", "" if settings.telegram_chat_id else
             " (TELEGRAM_CHAT_ID empty: send /start to the bot to get it)")


def stop():
    global _thread
    _stop.set()
    _thread = None


# ------------------------------------------------------------------ scheduled

_both_ok_sent: set = set()


def login_reminder():
    """Runs every 10 minutes from TELEGRAM_LOGIN_REMINDER until LOGIN_REMINDER_UNTIL on weekdays.
    Reminds about whichever login is missing (tradelog's Kite app, OpenAlgo's Kite app)."""
    if not can_send():
        return
    db = SessionLocal()
    try:
        kite_ok = bool(kite_service.current_session(db))
    finally:
        db.close()
    oa = openalgo_ok()  # None = paper trading not configured
    today = now_ist().date()
    if kite_ok and oa is not False:
        if today not in _both_ok_sent and oa is not None:
            _both_ok_sent.add(today)
            send("✅ Both logins done: tradelog (Kite Personal) and OpenAlgo (Kite Connect).")
        return
    parts = [f"☀️ Logins needed for {now_ist():%a %d %b}:"]
    if not kite_ok:
        parts += ["", "<b>1. TradeLog</b> (your real trades)", login_message()]
    if oa is False:
        parts += ["", "<b>2. OpenAlgo</b> (paper trading prices)", openalgo_login_message()]
    send("\n".join(parts))


def send_reports(include_weekly: bool):
    if not can_send():
        return
    from . import reports
    db = SessionLocal()
    try:
        if settings.telegram_daily_report:
            send(reports.daily_report(db))
        if include_weekly and settings.telegram_weekly_report:
            time.sleep(1)
            send(reports.weekly_report(db))
    finally:
        db.close()


def send_paper_reports(led: dict | None, include_weekly: bool):
    if not can_send():
        return
    from . import reports
    db = SessionLocal()
    try:
        send(reports.paper_daily_report(db, led))
        if led:
            send_document(os.path.join(led["folder"], "ledger.csv"), f"Paper ledger {led['day']}")
        if include_weekly:
            time.sleep(1)
            send(reports.paper_weekly_report(db))
    finally:
        db.close()
