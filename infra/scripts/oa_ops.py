#!/usr/bin/env python3
"""trade-sniper VM helper (OpenAlgo + nse_data): Telegram notifications + daily trade summary.

Standard library only (runs on the stock Ubuntu python3).

    oa_ops.py up             "VM up" message (startup script)
    oa_ops.py stop           "VM stopping" message (shutdown script)
    oa_ops.py holiday-check  exit 0 + message if today is an NSE holiday and the
                             VM booted inside the morning window, else exit 1
    oa_ops.py summary        trades, realised P&L, positions, holdings, funds
    oa_ops.py login-check    Kite login reminder (timer at login_check_times)
    oa_ops.py test           send a test message
    oa_ops.py agent          long-running (openalgo-agent.service): Telegram /stop and
                             button actions from Pub/Sub, one-time /autostop and the
                             /start force maintenance auto-stop
    oa_ops.py orders         print the open orders (debug)
    oa_ops.py nse-data-env   (root) write /run/trade-sniper/nse_data.env (Telegram token + chat
                             for nse_data, from Secret Manager; tmpfs, rewritten every boot)
    oa_ops.py deploy-key PATH  (root) write the GitHub deploy key secret to PATH (mode 600)
    oa_ops.py nse-data-status  print the nse_data health line used in the summary

Config:  /opt/openalgo-ops/config.json  (from instance metadata, non-secret)
         /opt/openalgo-ops/rules.py     (shared time rules, also from metadata)
Secrets: Secret Manager (Telegram bot token, OpenAlgo API key), read with the
         VM service account through the metadata server.
"""
from __future__ import annotations

import base64
import html
import json
import os
import socket
import subprocess
import sys
import time as _time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

CONFIG_PATH = "/opt/openalgo-ops/config.json"
METADATA = "http://metadata.google.internal/computeMetadata/v1"
OPENALGO = "http://127.0.0.1:5000/api/v1"
TG_LIMIT = 3900  # Telegram max is 4096 chars
# /run is a tmpfs: these markers vanish at every boot
STOP_REASON_FILE = "/run/openalgo-stop-reason"
LOGIN_OK_FILE = "/run/openalgo-login-ok"
LOGIN_WARN_FILE = "/run/openalgo-login-warned"


# --------------------------------------------------------------------- utils --
def load_cfg() -> dict:
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


CFG = load_cfg()
TZ = ZoneInfo(CFG.get("timezone") or "Asia/Kolkata")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rules  # noqa: E402  (shared with the Cloud Function; delivered via metadata)

RCFG = rules.Config(
    market_open=rules.hm(CFG.get("market_open_time") or "09:15"),
    market_close=rules.hm(CFG.get("market_close_time") or "15:30"),
    start_open=rules.hm(CFG.get("start_window_open") or "08:00"),
    schedule_start=rules.hm(CFG.get("schedule_start_time") or "08:00"),
    schedule_stop=rules.hm(CFG.get("schedule_stop_time") or "17:30"),
    warn_minutes=int(CFG.get("autostop_warn_minutes") or 5),
    force_hours=float(CFG.get("force_autostop_hours") or 2),
    force_max_hours=float(CFG.get("force_max_hours") or 6),
    holidays=frozenset(CFG.get("nse_holidays") or []),
)


def now() -> datetime:
    return datetime.now(TZ)


def http(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = 15) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    hdrs = {"Content-Type": "application/json", **(headers or {})}
    req = urllib.request.Request(url, data=body, headers=hdrs, method="POST" if body else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def metadata(path: str) -> str:
    req = urllib.request.Request(f"{METADATA}/{path}", headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode()


def md_attr(key: str) -> str | None:
    """Current instance metadata attribute (live, not the boot-time copy)."""
    try:
        return metadata(f"instance/attributes/{key}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def gtoken() -> str:
    return json.loads(metadata("instance/service-accounts/default/token"))["access_token"]


def gapi(url: str, data: dict | None = None, timeout: int = 20) -> dict:
    return http(url, data, headers={"Authorization": f"Bearer {gtoken()}"}, timeout=timeout)


_SECRET_CACHE: dict[str, tuple[float, str]] = {}


def secret(name: str, ttl: int = 0) -> str | None:
    """Latest version of a Secret Manager secret, or None if missing/empty.
    ttl > 0 caches the value in this process (used by the long-running agent)."""
    hit = _SECRET_CACHE.get(name)
    if ttl and hit and _time.time() - hit[0] < ttl:
        return hit[1]
    try:
        url = (f"https://secretmanager.googleapis.com/v1/projects/{CFG['project_id']}"
               f"/secrets/{name}/versions/latest:access")
        res = gapi(url)
        val = base64.b64decode(res["payload"]["data"]).decode().strip()
        if val:
            _SECRET_CACHE[name] = (_time.time(), val)
        return val or None
    except Exception as exc:  # noqa: BLE001
        print(f"secret {name}: {exc}", file=sys.stderr)
        return None


def telegram(text: str, buttons: list | None = None) -> bool:
    token = secret(CFG["telegram_secret"], ttl=300)
    if not token:
        print("telegram bot token secret is empty - message not sent", file=sys.stderr)
        return False
    if len(text) > TG_LIMIT:
        text = text[:TG_LIMIT] + "\n…(truncated)"
    payload = {"chat_id": CFG["telegram_chat_id"], "text": text,
               "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        res = http(f"https://api.telegram.org/bot{token}/sendMessage", payload)
        return bool(res.get("ok"))
    except urllib.error.HTTPError as exc:
        print(f"telegram error {exc.code}: {exc.read().decode()[:300]}", file=sys.stderr)
        return False
    except Exception as exc:  # noqa: BLE001
        print(f"telegram error: {exc}", file=sys.stderr)
        return False


def esc(v) -> str:
    return html.escape(str(v))


def num(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def inr(v) -> str:
    x = num(v)
    sign = "+" if x > 0 else ("-" if x < 0 else "")
    return f"{sign}₹{abs(x):,.2f}"


def host_info() -> tuple[str, str]:
    name = socket.gethostname()
    try:
        ip = metadata("instance/network-interfaces/0/access-configs/0/external-ip")
    except Exception:  # noqa: BLE001
        ip = "unknown"
    return name, ip


def service_active(unit: str) -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", unit]).returncode == 0


def openalgo_http_ok() -> bool:
    try:
        urllib.request.urlopen("http://127.0.0.1:5000/", timeout=3)
        return True
    except urllib.error.HTTPError:
        return True  # it answered
    except Exception:  # noqa: BLE001
        return False


def tunnel_cmd() -> str:
    inst = CFG.get("instance_name") or socket.gethostname()
    return (f"gcloud compute ssh {inst} --zone {CFG.get('zone', '')} --project {CFG.get('project_id', '')} "
            f"--tunnel-through-iap -- -N -L 5000:127.0.0.1:5000")


def login_help() -> str:
    return (f"Tunnel:\n<code>{esc(tunnel_cmd())}</code>\n"
            f"Then open http://127.0.0.1:5000 → Login with Zerodha")


def hm_minutes(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


# ------------------------------------------------------------------ commands --
def boot_epoch() -> float:
    with open("/proc/uptime", encoding="ascii") as fh:
        return _time.time() - float(fh.read().split()[0])


def boot_start_reason() -> str:
    """'force' / 'telegram' when the bot started THIS boot (oa-start-reason written
    up to 15 min before the boot), else 'scheduled/manual'."""
    try:
        raw = md_attr("oa-start-reason") or ""
        reason, _, ts = raw.partition("@")
        if reason in ("force", "telegram") and -120 <= boot_epoch() - int(ts) <= 900:
            return reason
    except Exception:  # noqa: BLE001
        pass
    return "scheduled/manual"


def cmd_up() -> int:
    name, ip = host_info()
    if service_active("openalgo") and openalgo_http_ok():
        oa = "✅ OpenAlgo running"
    elif service_active("openalgo"):
        oa = "⏳ OpenAlgo starting (not answering yet)"
    else:
        oa = "⚠️ OpenAlgo NOT running (installed? see journalctl -u openalgo)"
    why = boot_start_reason()
    if why == "force":
        head, tail = "🛠️ <b>VM up - maintenance start (forced)</b>", ""
        st = force_state()
        if st:
            tail = (f"\n⏱️ Maintenance auto-stop at {rules.fmt_hm(st['stop'])} "
                    f"(warning {RCFG.warn_minutes} min before).")
    else:
        head = "🟢 <b>VM up</b>" + (" (Telegram /start)" if why == "telegram" else "")
        tail = f"\n\n👉 Log in to Kite before {rules.fmt_hm(RCFG.market_open)}."
    target = autostop_target()
    if target:
        tail += f"\n⏱️ Auto-stop {rules.fmt_when(target, now())}."
    msg = (f"{head} {now():%a %d %b %H:%M}\n"
           f"Host: {esc(name)}\nStatic IP: <code>{esc(ip)}</code>\n{oa}{tail}\n{login_help()}")
    return 0 if telegram(msg) else 1


def stop_reason() -> str:
    try:
        with open(STOP_REASON_FILE, encoding="utf-8") as fh:
            reason = fh.read().strip()
        if reason:
            return reason
    except OSError:
        pass
    sched = CFG.get("schedule_stop_time") or ""
    t = now()
    if sched and t.weekday() < 5:
        try:
            if abs(hm_minutes(t.strftime("%H:%M")) - hm_minutes(sched)) <= 10:
                return "scheduled"
        except ValueError:
            pass
    return "manual"


def cmd_stop() -> int:
    name, _ = host_info()
    reason = stop_reason()
    return 0 if telegram(f"🔴 <b>VM stopping</b> {now():%a %d %b %H:%M} "
                         f"(reason: {esc(reason)}, {esc(name)})") else 1


def cmd_login_check() -> int:
    """Remind until Kite is logged in; then confirm once. Silent afterwards."""
    if os.path.exists(LOGIN_OK_FILE):
        return 0
    t = now()
    if t.strftime("%Y-%m-%d") in set(CFG.get("nse_holidays") or []):
        return 0
    times = sorted(CFG.get("login_check_times") or ["09:05"])
    last = t.strftime("%H:%M") >= times[-1]

    if not openalgo_http_ok():
        if not os.path.exists(LOGIN_WARN_FILE):
            open(LOGIN_WARN_FILE, "w").close()
            telegram("⚠️ <b>OpenAlgo is not running</b> - cannot check the Kite login.\n"
                     "SSH in and check: <code>sudo journalctl -u openalgo -n 50</code>")
        return 1
    apikey = secret(CFG["openalgo_api_secret"])
    if not apikey:
        if not os.path.exists(LOGIN_WARN_FILE):
            open(LOGIN_WARN_FILE, "w").close()
            telegram("⚠️ OpenAlgo API key secret is empty - login check disabled. "
                     "Add it in Secret Manager.")
        return 1

    ok, data = oa_call("funds", apikey)
    if ok:
        open(LOGIN_OK_FILE, "w").close()
        cash = num(data.get("availablecash")) if isinstance(data, dict) else 0
        telegram(f"✅ <b>Kite session active</b> {t:%H:%M} (available cash ₹{cash:,.0f})")
        return 0

    if last:
        telegram(f"⚠️ <b>Market opens soon - Kite still NOT logged in</b> ({t:%H:%M})\n{login_help()}")
    else:
        telegram(f"⏰ <b>Kite not logged in yet</b> ({t:%H:%M})\n{login_help()}")
    return 0


def cmd_holiday_check() -> int:
    t = now()
    today = t.strftime("%Y-%m-%d")
    if today not in set(CFG.get("nse_holidays") or []):
        return 1
    if boot_start_reason() == "force":
        print(f"holiday {today} but this is a forced maintenance start: staying up")
        return 1
    start = CFG.get("holiday_window_start") or "07:45"
    end = CFG.get("holiday_window_end") or "08:45"
    hm = t.strftime("%H:%M")
    if not (start <= hm <= end):
        print(f"holiday {today} but boot at {hm} is outside {start}-{end}: staying up")
        return 1
    try:
        with open(STOP_REASON_FILE, "w", encoding="utf-8") as fh:
            fh.write("NSE holiday")
    except OSError:
        pass
    telegram(f"🏖️ <b>NSE holiday</b> ({today}) - VM shutting down.")
    return 0


def oa_call(endpoint: str, apikey: str, **extra) -> tuple[bool, object]:
    try:
        res = http(f"{OPENALGO}/{endpoint}", {"apikey": apikey, **extra}, timeout=20)
    except urllib.error.HTTPError as exc:
        try:
            msg = json.loads(exc.read().decode()).get("message", str(exc))
        except Exception:  # noqa: BLE001
            msg = str(exc)
        return False, msg
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if res.get("status") != "success":
        return False, res.get("message", "unknown error")
    return True, res.get("data")


def cmd_summary() -> int:
    head = f"📊 <b>Daily summary</b> {now():%a %d %b %Y %H:%M}\n"

    if not openalgo_http_ok():
        return 0 if telegram(head + "⚠️ OpenAlgo is not running - no data.") else 1
    apikey = secret(CFG["openalgo_api_secret"])
    if not apikey:
        return 0 if telegram(head + "⚠️ OpenAlgo API key secret is empty - add it in Secret Manager.") else 1

    ok, funds = oa_call("funds", apikey)
    if not ok:
        return 0 if telegram(head + f"⚠️ Kite not logged in today (or session expired).\n<i>{esc(funds)}</i>") else 1

    lines = [head]

    # trades
    ok, trades = oa_call("tradebook", apikey)
    trades = trades if ok and isinstance(trades, list) else []
    if not ok:
        lines.append(f"Trades: error - {esc(trades)}")
    elif not trades:
        lines.append("🧾 <b>Trades today:</b> none")
    else:
        buy_v = sum(num(t.get("trade_value")) for t in trades if str(t.get("action")).upper() == "BUY")
        sell_v = sum(num(t.get("trade_value")) for t in trades if str(t.get("action")).upper() == "SELL")
        lines.append(f"🧾 <b>Trades today: {len(trades)}</b>  (buy ₹{buy_v:,.0f} / sell ₹{sell_v:,.0f})")
        for t in trades[:25]:
            lines.append(f"• {esc(t.get('timestamp', ''))} {esc(t.get('action'))} "
                         f"{num(t.get('quantity')):g} {esc(t.get('symbol'))} @ {num(t.get('average_price')):,.2f} "
                         f"[{esc(t.get('product', ''))}]")
        if len(trades) > 25:
            lines.append(f"…and {len(trades) - 25} more")

    # P&L from funds
    if isinstance(funds, dict):
        lines.append("")
        lines.append(f"💰 <b>Realised P&amp;L:</b> {inr(funds.get('m2mrealized'))}")
        lines.append(f"📈 <b>Unrealised (M2M):</b> {inr(funds.get('m2munrealized'))}")

    # positions
    ok, pos = oa_call("positionbook", apikey)
    pos = pos if ok and isinstance(pos, list) else []
    open_pos = [p for p in pos if num(p.get("quantity")) != 0]
    lines.append("")
    if not ok:
        lines.append("Positions: error")
    elif not open_pos:
        lines.append("📂 <b>Open positions:</b> none")
    else:
        lines.append(f"📂 <b>Open positions: {len(open_pos)}</b>")
        for p in open_pos[:20]:
            lines.append(f"• {esc(p.get('symbol'))} {num(p.get('quantity')):g} @ {num(p.get('average_price')):,.2f} "
                         f"LTP {num(p.get('ltp')):,.2f}  {inr(p.get('pnl'))} [{esc(p.get('product', ''))}]")

    # holdings
    ok, hold = oa_call("holdings", apikey)
    lines.append("")
    if ok and isinstance(hold, dict):
        st = hold.get("statistics") or {}
        items = hold.get("holdings") or []
        lines.append(f"🏦 <b>Holdings: {len(items)}</b>  value ₹{num(st.get('totalholdingvalue')):,.0f} "
                     f"(invested ₹{num(st.get('totalinvvalue')):,.0f})")
        lines.append(f"   Total P&amp;L {inr(st.get('totalprofitandloss'))} "
                     f"({num(st.get('totalpnlpercentage')):+.2f}%)")
        movers = sorted(items, key=lambda h: num(h.get("pnl")))
        if len(movers) >= 2:
            worst, best = movers[0], movers[-1]
            lines.append(f"   Best {esc(best.get('symbol'))} {inr(best.get('pnl'))} | "
                         f"Worst {esc(worst.get('symbol'))} {inr(worst.get('pnl'))}")
    else:
        lines.append(f"Holdings: error - {esc(hold)}")

    # funds
    if isinstance(funds, dict):
        lines.append("")
        lines.append(f"💵 <b>Available cash:</b> ₹{num(funds.get('availablecash')):,.2f}  "
                     f"| Used margin ₹{num(funds.get('utiliseddebits')):,.2f}  "
                     f"| Collateral ₹{num(funds.get('collateral')):,.2f}")

    nd = nse_data_status()
    if nd:
        lines.append("")
        lines.append(nd)

    return 0 if telegram("\n".join(lines)) else 1


def cmd_test() -> int:
    name, ip = host_info()
    ok = telegram(f"✅ Test from {esc(name)} ({esc(ip)}) at {now():%H:%M:%S}")
    print("sent" if ok else "FAILED")
    return 0 if ok else 1


# ===================================================================== agent ==
# Telegram /stop + buttons (Pub/Sub), one-time /autostop, /start force auto-stop.
COMPUTE = "https://compute.googleapis.com/compute/v1"
MD_AUTOSTOP, MD_FORCE, MD_STOP_REASON = "oa-autostop", "oa-force-stop", "oa-stop-reason"
DONE_STATUSES = {"complete", "completed", "filled", "rejected", "cancelled", "canceled", "expired"}
BUTTON_TTL = 120
MSG_MAX_AGE = 180  # ignore Pub/Sub commands older than this (seconds)
POLL_SECONDS = 3
TIMER_EVERY = 20   # metadata (auto-stop keys) re-read interval, seconds


def _inst_url() -> str:
    return (f"{COMPUTE}/projects/{CFG['project_id']}/zones/{CFG['zone']}"
            f"/instances/{CFG['instance_name']}")


def md_set(changes: dict) -> None:
    """Set (str) / delete (None) instance metadata keys via the Compute API."""
    for attempt in range(3):
        md = gapi(_inst_url()).get("metadata") or {}
        items = [it for it in md.get("items") or [] if it.get("key") not in changes]
        items += [{"key": k, "value": v} for k, v in changes.items() if v is not None]
        try:
            gapi(f"{_inst_url()}/setMetadata", {"fingerprint": md.get("fingerprint"), "items": items})
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 412 and attempt < 2:
                continue
            raise


def autostop_target() -> datetime | None:
    try:
        return rules.parse_iso(md_attr(MD_AUTOSTOP), TZ)
    except Exception:  # noqa: BLE001
        return None


def force_state() -> dict | None:
    try:
        raw = md_attr(MD_FORCE)
        if not raw:
            return None
        d = json.loads(raw)
        st = {k: rules.parse_iso(d.get(k), TZ) for k in ("started", "stop", "max")}
        return st if all(st.values()) else None
    except Exception:  # noqa: BLE001
        return None


def btn(text: str, code: str, ttl: float = BUTTON_TTL, arg: str = "") -> dict:
    return {"text": text, "callback_data": rules.make_cb(code, _time.time() + ttl, arg)}


def open_orders() -> tuple[list | None, str]:
    """(orders, '') or (None, reason) when the order book can't be read."""
    if not openalgo_http_ok():
        return None, "OpenAlgo is not running"
    apikey = secret(CFG["openalgo_api_secret"], ttl=300)
    if not apikey:
        return None, "OpenAlgo API key secret is empty"
    ok, data = oa_call("orderbook", apikey)
    if not ok:
        return None, f"order book unavailable (Kite logged in?): {data}"
    orders = data.get("orders", []) if isinstance(data, dict) else (data or [])
    return [o for o in orders if str(o.get("order_status", "")).strip().lower() not in DONE_STATUSES], ""


def fmt_orders(orders: list, limit: int = 15) -> str:
    lines = []
    for o in orders[:limit]:
        price = num(o.get("price"))
        trig = num(o.get("trigger_price"))
        px = f"@ {price:,.2f}" if price else "@ MKT"
        if trig:
            px += f" (trg {trig:,.2f})"
        lines.append(f"• {esc(o.get('action', ''))} {num(o.get('quantity')):g} {esc(o.get('symbol', ''))} "
                     f"{px} {esc(o.get('pricetype', ''))} [{esc(o.get('product', ''))}] "
                     f"<i>{esc(o.get('order_status', ''))}</i> <code>{esc(o.get('orderid', ''))}</code>")
    if len(orders) > limit:
        lines.append(f"…and {len(orders) - limit} more")
    return "\n".join(lines)


def cancel_orders(orders: list) -> tuple[list, list]:
    apikey = secret(CFG["openalgo_api_secret"], ttl=300) or ""
    done, failed = [], []
    for o in orders:
        oid = str(o.get("orderid", ""))
        ok, res = oa_call("cancelorder", apikey, strategy="Telegram", orderid=oid)
        (done if ok else failed).append((o, "" if ok else str(res)))
    return done, failed


def do_stop(reason: str, note: str = "") -> None:
    """Record the reason (shutdown message + 17:40 check), clear one-shot keys, stop self."""
    try:
        with open(STOP_REASON_FILE, "w", encoding="utf-8") as fh:
            fh.write(reason)
    except OSError:
        pass
    try:
        md_set({MD_STOP_REASON: f"{reason}@{int(_time.time())}", MD_AUTOSTOP: None, MD_FORCE: None})
    except Exception as exc:  # noqa: BLE001 - still stop
        print(f"md_set before stop failed: {exc}", file=sys.stderr)
    if note:
        telegram(note)
    gapi(f"{_inst_url()}/stop", {})


def stop_request() -> None:
    """/stop (or a 'Stop now' button): stop right away, or ask when orders are open."""
    orders, err = open_orders()
    if orders is None:
        telegram(f"⚠️ <b>Can't check open orders</b>: {esc(err)}\nStop the VM anyway?",
                 [[btn("Stop anyway", "sa"), btn("Cancel", "x")]])
        return
    if not orders:
        do_stop("telegram", "✅ No open orders - stopping the VM.")
        return
    telegram(f"📋 <b>{len(orders)} open order(s)</b> - stop the VM?\n{fmt_orders(orders)}\n\n"
             "<i>Stopping does not cancel orders at the broker.</i>",
             [[btn("Cancel stop", "x")],
              [btn("Cancel orders & stop", "co"), btn("Stop anyway", "sa")]])


def cancel_and_stop(reason: str = "telegram") -> None:
    orders, err = open_orders()
    if orders is None:
        telegram(f"⚠️ Can't read the order book: {esc(err)}. VM NOT stopped.",
                 [[btn("Stop anyway", "sa"), btn("Cancel", "x")]])
        return
    if orders:
        done, failed = cancel_orders(orders)
        _time.sleep(2)
        left, _ = open_orders()
        if left is None or left:
            lines = [f"⚠️ Cancelled {len(done)}, failed {len(failed)}. <b>VM NOT stopped.</b>"]
            for o, why in failed[:10]:
                lines.append(f"• <code>{esc(o.get('orderid'))}</code> {esc(o.get('symbol'))}: {esc(why)}")
            if left:
                lines.append(f"Still open:\n{fmt_orders(left)}")
            telegram("\n".join(lines), [[btn("Stop anyway", "sa"), btn("Cancel", "x")]])
            return
        do_stop(reason, f"✅ Cancelled {len(done)} order(s) - stopping the VM.")
        return
    do_stop(reason, "✅ No open orders - stopping the VM.")


def stop_anyway(reason: str = "telegram") -> None:
    orders, _ = open_orders()
    note = "🔴 Stopping the VM."
    if orders:
        note += f"\n⚠️ <b>{len(orders)} open order(s) stay at the broker:</b>\n{fmt_orders(orders)}"
    do_stop(reason, note)


def status_reply() -> None:
    lines = ["🔎 <b>On the VM</b>"]
    if not service_active("openalgo"):
        lines.append("⚠️ OpenAlgo service not running")
    elif not openalgo_http_ok():
        lines.append("⏳ OpenAlgo not answering yet")
    else:
        lines.append("✅ OpenAlgo running")
        apikey = secret(CFG["openalgo_api_secret"], ttl=300)
        ok, funds = oa_call("funds", apikey) if apikey else (False, "API key secret empty")
        lines.append("✅ Kite session active" if ok else f"⚠️ Kite not logged in ({esc(funds)})")
        if ok:
            orders, err = open_orders()
            if orders is None:
                lines.append(f"Orders: {esc(err)}")
            elif orders:
                lines.append(f"📋 {len(orders)} open order(s):\n{fmt_orders(orders, 10)}")
            else:
                lines.append("📋 No open orders")
    telegram("\n".join(lines))


def handle_cmd(msg: dict) -> None:
    kind = msg.get("type")
    if kind == "stop":
        stop_request()
    elif kind == "status":
        status_reply()
    elif kind == "button":
        code = msg.get("code")
        if code == "co":
            cancel_and_stop()
        elif code == "sa":
            stop_anyway()
        elif code == "sn":
            stop_request()


class Timers:
    """One-time auto-stop + maintenance auto-stop, checked every agent loop."""

    def __init__(self) -> None:
        self.boot = boot_epoch()
        self.warned: set[str] = set()
        self.stopping_since = 0.0
        self.last_tick = 0.0

    def tick(self) -> None:
        if _time.time() - self.stopping_since < 300:  # stop already requested
            return
        if _time.time() - self.last_tick < TIMER_EVERY:
            return
        self.last_tick = _time.time()
        t = now()
        self._autostop(t)
        self._force(t)

    def _stop(self, reason: str) -> None:
        self.stopping_since = _time.time()
        stop_anyway(reason)

    def _autostop(self, t: datetime) -> None:
        target = autostop_target()
        if not target:
            return
        if target.timestamp() < self.boot or t - target > timedelta(minutes=10):
            print(f"auto-stop {target.isoformat()} expired (VM was off) - clearing")
            md_set({MD_AUTOSTOP: None})
            return
        key = f"a{target.isoformat()}"
        if t >= target:
            label = f"auto-stop {rules.fmt_hm(target)}"
            telegram(f"⏱️ <b>Auto-stop {rules.fmt_hm(target)}</b> - sending the summary, then stopping.")
            try:
                cmd_summary()
            except Exception as exc:  # noqa: BLE001
                print(f"summary before auto-stop failed: {exc}", file=sys.stderr)
            self._stop(label)
            return
        if t >= target - timedelta(minutes=RCFG.warn_minutes) and key not in self.warned:
            self.warned.add(key)
            orders, err = open_orders()
            if orders is None:
                info = f"Orders: {esc(err)}"
            elif orders:
                info = f"📋 <b>{len(orders)} open order(s)</b> (stay at the broker):\n{fmt_orders(orders)}"
            else:
                info = "📋 No open orders."
            ttl = (target - t).total_seconds() + 60
            telegram(f"⏱️ <b>VM auto-stops at {rules.fmt_hm(target)}</b> "
                     f"(in {max(1, round((target - t).total_seconds() / 60))} min).\n{info}",
                     [[btn("Postpone 15 min", "pp", ttl, str(int(target.timestamp()))),
                       btn("Cancel auto-stop", "ac", ttl)],
                      [btn("Cancel orders & stop now", "co", ttl)]])

    def _force(self, t: datetime) -> None:
        st = force_state()
        if not st:
            return
        stale = not (-120 <= self.boot - st["started"].timestamp() <= 900)
        if stale or st["stop"].timestamp() < self.boot:
            print("maintenance session key is not from this boot - clearing")
            md_set({MD_FORCE: None})
            return
        if rules.force_superseded(st["started"], t, RCFG):
            md_set({MD_FORCE: None})
            telegram(f"📈 <b>Trading day began</b> - maintenance auto-stop cancelled. "
                     f"The normal {rules.fmt_hm(RCFG.schedule_stop)} stop applies.")
            return
        key = f"f{st['stop'].isoformat()}"
        if t >= st["stop"]:
            self._stop("maintenance auto-stop")
            return
        if t >= st["stop"] - timedelta(minutes=RCFG.warn_minutes) and key not in self.warned:
            self.warned.add(key)
            orders, _ = open_orders()
            info = f"\n📋 {len(orders)} open order(s):\n{fmt_orders(orders)}" if orders else ""
            ttl = (st["stop"] - t).total_seconds() + 60
            row = [btn("+1 h", "fx", ttl)] if st["stop"] < st["max"] else []
            telegram(f"🛠️ <b>Maintenance VM stops at {rules.fmt_hm(st['stop'])}</b>{info}",
                     [row + [btn("Stop now", "sn", ttl), btn("Cancel stop", "fc", ttl)]])


def pull(sub: str) -> list:
    """Short poll (returns at once). ~1 KB billed per call: 3 s polling during market
    hours is ~0.2 GB/month, far inside the 10 GiB Pub/Sub free tier."""
    res = gapi(f"https://pubsub.googleapis.com/v1/{sub}:pull",
               {"maxMessages": 10, "returnImmediately": True})
    msgs = res.get("receivedMessages", [])
    if msgs:
        gapi(f"https://pubsub.googleapis.com/v1/{sub}:acknowledge",
             {"ackIds": [m["ackId"] for m in msgs]})
    out = []
    for m in msgs:
        try:
            out.append(json.loads(base64.b64decode(m["message"].get("data", "")).decode()))
        except Exception:  # noqa: BLE001
            continue
    return out


def cmd_agent() -> int:
    sub = CFG.get("cmd_subscription") or ""
    if not sub:
        print("cmd_subscription missing in config.json - agent disabled")
        return 0
    timers = Timers()
    print(f"agent up, subscription {sub}")
    errors = 0
    while True:
        try:
            timers.tick()
            for msg in pull(sub):
                if _time.time() - num(msg.get("ts")) > MSG_MAX_AGE:
                    print(f"ignoring stale command {msg}")
                    continue
                print(f"command {msg}")
                try:
                    handle_cmd(msg)
                except Exception as exc:  # noqa: BLE001
                    print(f"command failed: {exc!r}", file=sys.stderr)
                    telegram(f"⚠️ VM agent error: {esc(exc)}")
            errors = 0
            _time.sleep(POLL_SECONDS)
        except Exception as exc:  # noqa: BLE001
            errors += 1
            print(f"agent loop error {errors}: {exc!r}", file=sys.stderr)
            _time.sleep(min(60, 5 * errors))


def cmd_orders() -> int:
    orders, err = open_orders()
    print(err if orders is None else (fmt_orders(orders) or "no open orders"))
    return 0 if orders is not None else 1


# ------------------------------------------------------------- trade_sniper --
RUN_DIR = "/run/trade-sniper"
NSE_DATA_ENV = f"{RUN_DIR}/nse_data.env"
NSE_DATA_HOME = "/var/lib/nse_data"


def _write_private(path: str, text: str, group: str | None = None, mode: int = 0o600) -> None:
    """Atomic write, owner root, optional group, created with `mode` before any data is written."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    if group:
        import grp
        os.chown(tmp, 0, grp.getgrnam(group).gr_gid)  # KeyError if the group does not exist
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def cmd_nse_data_env() -> int:
    """Telegram settings for nse_data (its alerts go to the same chat). Root only."""
    token = secret(CFG["telegram_secret"]) or ""
    if not token:
        print("telegram bot token secret is empty - nse_data alerts stay in its DB/log only", file=sys.stderr)
    lines = [f"TELEGRAM_CHAT_ID={CFG.get('telegram_chat_id', '')}"]
    if token:
        lines.append(f"TELEGRAM_BOT_TOKEN={token}")
    else:
        lines.append("TELEGRAM_ENABLED=false")
    os.makedirs(RUN_DIR, mode=0o755, exist_ok=True)
    _write_private(NSE_DATA_ENV, "\n".join(lines) + "\n", group="nse_data", mode=0o640)
    print(f"wrote {NSE_DATA_ENV}")
    return 0


def cmd_deploy_key() -> int:
    """Write the GitHub deploy key (private SSH key) to argv[2]. Root only."""
    if len(sys.argv) != 3:
        print("usage: oa_ops.py deploy-key PATH", file=sys.stderr)
        return 2
    name = CFG.get("github_deploy_key_secret") or ""
    key = secret(name) if name else None
    if not key:
        print(f"deploy key secret '{name}' is empty - add it (terraform output secret_commands)", file=sys.stderr)
        return 1
    _write_private(sys.argv[2], key.strip() + "\n", mode=0o600)
    print(f"wrote {sys.argv[2]}")
    return 0


def nse_data_status() -> str:
    """One summary line: reference snapshot of today + last results tick. '' if not installed."""
    if not os.path.isdir(NSE_DATA_HOME):
        return ""
    today = now().strftime("%Y-%m-%d")
    snap = os.path.join(NSE_DATA_HOME, "refdata", f"reference_snapshot_{today}.json")
    try:
        with open(snap, encoding="utf-8") as fh:
            s = json.load(fh)
        ds = s.get("datasets") or {}
        bad = sorted(k for k, v in ds.items() if not (v or {}).get("ok"))
        ok_n = len(ds) - len(bad)
        ref = (f"✅ reference data {ok_n}/{len(ds)}" if not bad
               else f"⚠️ reference data {ok_n}/{len(ds)} (failed: {esc(', '.join(bad))}) - no buys today")
    except FileNotFoundError:
        ref = "⚠️ reference data: no snapshot today"
    except Exception as exc:  # noqa: BLE001
        ref = f"⚠️ reference data: unreadable ({esc(exc)})"
    res = subprocess.run(["systemctl", "show", "-p", "Result", "--value", "nse-data-tick.service"],
                         capture_output=True, text=True).stdout.strip()
    tick = "✅ results tick ok" if res == "success" else f"⚠️ results tick: {esc(res or 'unknown')}"
    return f"🗂️ <b>nse_data:</b> {ref} | {tick}"


def cmd_nse_data_status() -> int:
    line = nse_data_status()
    print(line or "nse_data not installed")
    return 0


COMMANDS = {
    "up": cmd_up,
    "stop": cmd_stop,
    "holiday-check": cmd_holiday_check,
    "summary": cmd_summary,
    "login-check": cmd_login_check,
    "test": cmd_test,
    "agent": cmd_agent,
    "orders": cmd_orders,
    "nse-data-env": cmd_nse_data_env,
    "deploy-key": cmd_deploy_key,
    "nse-data-status": cmd_nse_data_status,
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    sys.exit(COMMANDS[sys.argv[1]]())
