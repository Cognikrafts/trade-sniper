#!/usr/bin/env python3
"""VM agent for the control bot (systemd: stack-agent.service). Stdlib only. Ported from infra/scripts/oa_ops.py.

  * Pulls the control bot's commands from Pub/Sub (subscription CMD_SUBSCRIPTION in /etc/stack.conf):
      status  -> reply with logins, Analyzer, live paper plans, executor heartbeat, pipeline, containers
      stop    -> stop now if nothing is at risk, else ask (run day-end & stop / stop anyway / cancel)
      button  -> de (day-end & stop), sa (stop anyway), sn (stop now, with the check)
  * Enforces the one-time /autostop (instance metadata ts-autostop): a warning with buttons
    AUTOSTOP_WARN_MINUTES before, then a short day-end (DB backup, uploads) and power-off.
  * Enforces the maintenance auto-stop of /start force (ts-force-stop): warning (+1 h / stop now / cancel),
    then power-off. On a trading day the session hands over to the normal day at the schedule start.

Before stopping it records the reason (ts-stop-reason + /run/stack-stop-reason), so the "VM stopping" message
and the off-VM monitor know the stop was on purpose.

    agent.py            run the agent (the service)
    agent.py force-active   exit 0 if a maintenance session is active (used by the startup script and day-end)
"""
from __future__ import annotations

import base64
import html
import json
import os
import subprocess
import sys
import time as _time
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rules  # noqa: E402

METADATA = "http://metadata.google.internal/computeMetadata/v1"
COMPUTE = "https://compute.googleapis.com/compute/v1"
STACK_CONF = "/etc/stack.conf"
TRADELOG_ENV = "/opt/stack/vm/tradelog.env"
DAY_END = "/opt/stack/vm/scripts/day-end.sh"
COMPOSE = "/opt/stack/vm/docker-compose.yml"
STOP_REASON_FILE = "/run/stack-stop-reason"
MD_AUTOSTOP, MD_FORCE, MD_STOP_REASON = "ts-autostop", "ts-force-stop", "ts-stop-reason"
BUTTON_TTL = 120
MSG_MAX_AGE = 180   # ignore commands older than this (seconds): a /stop sent while the VM was off must not run
POLL_SECONDS = 3
TIMER_EVERY = 20


def read_kv(path: str) -> dict:
    out = {}
    try:
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


CONF = read_kv(STACK_CONF)
TZ = ZoneInfo(CONF.get("TZ_NAME") or "Asia/Kolkata")
RCFG = rules.Config(
    schedule_start=rules.hm(CONF.get("SCHEDULE_START_TIME") or "06:45"),
    schedule_stop=rules.hm(CONF.get("FALLBACK_STOP_TIME") or "17:30"),
    warn_minutes=int(CONF.get("AUTOSTOP_WARN_MINUTES") or 5),
)
HEALTH_URL = f"http://127.0.0.1:{CONF.get('APP_PORT') or 8080}/api/health/detail"


def now() -> datetime:
    return datetime.now(TZ)


def esc(v) -> str:
    return html.escape(str(v), quote=False)


# ------------------------------------------------------------------ HTTP / GCP --
def http(url: str, data: dict | None = None, headers: dict | None = None, timeout: int = 20) -> dict:
    body = json.dumps(data).encode() if data is not None else None
    req = urllib.request.Request(url, data=body, method="POST" if body is not None else "GET",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode() or "{}"
    return json.loads(raw)


def metadata(path: str) -> str:
    req = urllib.request.Request(f"{METADATA}/{path}", headers={"Metadata-Flavor": "Google"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read().decode()


def md_attr(key: str) -> str | None:
    try:
        return metadata(f"instance/attributes/{key}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


_tok: tuple[float, str] = (0.0, "")


def gtoken() -> str:
    global _tok
    if _time.time() > _tok[0]:
        d = json.loads(metadata("instance/service-accounts/default/token"))
        _tok = (_time.time() + int(d.get("expires_in", 300)) - 60, d["access_token"])
    return _tok[1]


def gapi(url: str, data: dict | None = None) -> dict:
    return http(url, data, headers={"Authorization": f"Bearer {gtoken()}"})


_IDS: dict = {}


def ids() -> dict:
    if not _IDS:
        _IDS.update(project=metadata("project/project-id"), zone=metadata("instance/zone").rsplit("/", 1)[-1],
                    name=metadata("instance/name"))
    return _IDS


def inst_url() -> str:
    i = ids()
    return f"{COMPUTE}/projects/{i['project']}/zones/{i['zone']}/instances/{i['name']}"


def md_set(changes: dict) -> None:
    for attempt in range(3):
        md = gapi(inst_url()).get("metadata") or {}
        items = [it for it in md.get("items") or [] if it.get("key") not in changes]
        items += [{"key": k, "value": v} for k, v in changes.items() if v is not None]
        try:
            gapi(f"{inst_url()}/setMetadata", {"fingerprint": md.get("fingerprint"), "items": items})
            return
        except urllib.error.HTTPError as exc:
            if exc.code == 412 and attempt < 2:
                continue
            raise


_secrets: dict[str, tuple[float, str]] = {}


def secret(name: str, ttl: int = 600) -> str:
    hit = _secrets.get(name)
    if hit and _time.time() - hit[0] < ttl:
        return hit[1]
    try:
        res = gapi(f"https://secretmanager.googleapis.com/v1/projects/{ids()['project']}"
                   f"/secrets/{name}/versions/latest:access")
        val = base64.b64decode(res["payload"]["data"]).decode().strip()
    except Exception as exc:  # noqa: BLE001
        print(f"secret {name}: {exc}", file=sys.stderr)
        val = ""
    _secrets[name] = (_time.time(), val)
    return val


# ------------------------------------------------------------------ Telegram --
def telegram(text: str, buttons: list | None = None) -> bool:
    """From the control bot (buttons work); falls back to the tradelog bot without buttons."""
    env = read_kv(TRADELOG_ENV)
    chat = env.get("TELEGRAM_CHAT_ID", "")
    token = secret(CONF.get("CONTROL_BOT_SECRET") or "control-bot-token")
    if not token:
        token, buttons = env.get("TELEGRAM_BOT_TOKEN", ""), None
    if not token or not chat:
        print(f"telegram not configured: {text}")
        return False
    payload = {"chat_id": chat, "text": text[:3900], "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        payload["reply_markup"] = {"inline_keyboard": buttons}
    try:
        return bool(http(f"https://api.telegram.org/bot{token}/sendMessage", payload).get("ok"))
    except Exception as exc:  # noqa: BLE001
        print(f"telegram error: {exc}", file=sys.stderr)
        return False


def btn(text: str, code: str, ttl: float = BUTTON_TTL, arg: str = "") -> dict:
    return {"text": text, "callback_data": rules.make_cb(code, _time.time() + ttl, arg)}


# ------------------------------------------------------------------ stack state --
def health() -> dict | None:
    try:
        return http(HEALTH_URL, timeout=25)
    except Exception:  # noqa: BLE001
        return None


def bad_containers() -> str:
    try:
        out = subprocess.run(["docker", "compose", "-f", COMPOSE, "ps", "-a", "--format",
                              "{{.Service}} {{.State}} {{.Health}}"], capture_output=True, text=True, timeout=30).stdout
    except Exception:  # noqa: BLE001
        return "?"
    bad = []
    for line in out.splitlines():
        p = line.split()
        if p and p[0] != "pipeline" and (len(p) < 2 or p[1] != "running" or (len(p) > 2 and p[2] == "unhealthy")):
            bad.append(" ".join(p))
    return ", ".join(bad)


def pipeline_running() -> bool:
    return subprocess.run(["systemctl", "is-active", "--quiet", "stack-pipeline.service"]).returncode == 0


def yn(v) -> str:
    return "✅" if v is True else "❌"


def risk(h: dict | None) -> list[str]:
    """What is lost by stopping now."""
    out = []
    if h is None:
        out.append("tradelog is not answering, so the paper plans can't be checked")
        return out
    plans = h.get("paper_plans") or {}
    held = sum(v for k, v in plans.items() if k in ("OPEN", "T1_DONE") and isinstance(v, int))
    pending = plans.get("PENDING", 0) if isinstance(plans.get("PENDING"), int) else 0
    if held:
        out.append(f"{held} open paper position(s): stop-loss/targets are not managed until the VM runs again")
    if pending:
        out.append(f"{pending} pending paper entr{'y' if pending == 1 else 'ies'} will not be placed")
    if not h.get("day_done"):
        out.append("today's ledger and reports are not done yet")
    if pipeline_running():
        out.append("the pipeline is still running (today's plan would be lost)")
    return out


# ------------------------------------------------------------------ stopping --
def record_stop(reason: str) -> None:
    try:
        with open(STOP_REASON_FILE, "w", encoding="utf-8") as fh:
            fh.write(reason)
    except OSError:
        pass
    try:
        md_set({MD_STOP_REASON: f"{reason}@{int(_time.time())}", MD_AUTOSTOP: None, MD_FORCE: None})
    except Exception as exc:  # noqa: BLE001 - still stop
        print(f"md_set before stop failed: {exc}", file=sys.stderr)


def stop_now(reason: str, note: str = "") -> None:
    record_stop(reason)
    if note:
        telegram(note)
    subprocess.Popen(["systemctl", "poweroff"])


def day_end_and_stop(reason: str, note: str = "") -> None:
    """Short day-end (no wait for the ledger marker): DB + OpenAlgo backup, ledger/outcomes upload, then power-off."""
    record_stop(reason)
    telegram(note or "🌙 Running a short day-end (backups, uploads), then the VM stops. The 🌙 summary follows.")
    env = {**os.environ, "DAY_END_WAIT_MINUTES": "0", "STOP_LABEL": reason}
    subprocess.Popen(["systemd-run", "--unit", f"stack-day-end-now-{int(_time.time())}", "--setenv",
                      "DAY_END_WAIT_MINUTES=0", "--setenv", f"STOP_LABEL={reason}", DAY_END], env=env)


def stop_request() -> None:
    h = health()
    at_risk = risk(h)
    if not at_risk:
        stop_now("telegram /stop", "✅ Nothing open and the day is closed - stopping the VM.")
        return
    telegram("⚠️ <b>Stop the VM now?</b>\n" + "\n".join(f"• {esc(r)}" for r in at_risk) +
             "\n\n<i>Day-end & stop</i> backs up and uploads first (~2 min).",
             [[btn("Day-end & stop", "de"), btn("Stop anyway", "sa")], [btn("Cancel", "x")]])


def status_reply() -> None:
    h = health()
    lines = ["🔎 <b>On the VM</b>"]
    bad = bad_containers()
    lines.append(f"Containers: {'✅ all running' if not bad else '⚠️ ' + esc(bad)}")
    if h is None:
        lines.append("tradelog: ❌ not answering")
    else:
        oa = h.get("openalgo") or {}
        age = h.get("executor_heartbeat_age_s")
        lines += [
            f"Kite (tradelog): {yn((h.get('kite') or {}).get('connected'))}",
            ("OpenAlgo: not configured" if not oa else
             f"OpenAlgo login: {yn(oa.get('broker_connected'))} · Analyzer: {'ON ✅' if oa.get('analyzer') else 'OFF ❌'}"),
            f"Plan ready: {yn(h.get('plan_ready'))}" + (" (pipeline running)" if pipeline_running() else ""),
            "Live paper plans: " + (", ".join(f"{k} {v}" for k, v in (h.get("paper_plans") or {}).items()) or "none"),
            "Executor: " + ("not run yet today" if age is None else f"last tick {int(age)} s ago"),
            f"Day closed: {yn(h.get('day_done'))}",
        ]
    telegram("\n".join(lines))


def handle_cmd(msg: dict) -> None:
    kind = msg.get("type")
    if kind == "stop":
        stop_request()
    elif kind == "status":
        status_reply()
    elif kind == "button":
        code = msg.get("code")
        if code == "de":
            day_end_and_stop("telegram /stop")
        elif code == "sa":
            stop_now("telegram /stop", "🔴 Stopping the VM now.")
        elif code == "sn":
            stop_request()


# ------------------------------------------------------------------ timers --
def boot_epoch() -> float:
    with open("/proc/uptime", encoding="ascii") as fh:
        return _time.time() - float(fh.read().split()[0])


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


def force_active(ref: datetime | None = None) -> dict | None:
    st = force_state()
    ref = ref or now()
    if not st or st["stop"] <= ref or rules.force_superseded(st["started"], ref, RCFG):
        return None
    return st


class Timers:
    def __init__(self) -> None:
        self.boot = boot_epoch()
        self.warned: set[str] = set()
        self.stopping_since = 0.0
        self.last_tick = 0.0

    def tick(self) -> None:
        if _time.time() - self.stopping_since < 300 or _time.time() - self.last_tick < TIMER_EVERY:
            return
        self.last_tick = _time.time()
        t = now()
        self._autostop(t)
        self._force(t)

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
            self.stopping_since = _time.time()
            day_end_and_stop(f"auto-stop {rules.fmt_hm(target)}",
                             f"⏱️ <b>Auto-stop {rules.fmt_hm(target)}</b>: short day-end (backups, uploads), then the VM stops.")
            return
        if t >= target - timedelta(minutes=RCFG.warn_minutes) and key not in self.warned:
            self.warned.add(key)
            at_risk = risk(health())
            ttl = (target - t).total_seconds() + 60
            telegram(f"⏱️ <b>VM auto-stops at {rules.fmt_hm(target)}</b> "
                     f"(in {max(1, round((target - t).total_seconds() / 60))} min)."
                     + ("".join(f"\n• {esc(r)}" for r in at_risk) if at_risk else ""),
                     [[btn("Postpone 15 min", "pp", ttl, str(int(target.timestamp()))), btn("Cancel auto-stop", "ac", ttl)],
                      [btn("Day-end & stop now", "de", ttl)]])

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
            telegram("📈 <b>Trading day began</b> - maintenance auto-stop cancelled. The normal day runs "
                     "(pipeline, paper trading, day-end).")
            return
        key = f"f{st['stop'].isoformat()}"
        if t >= st["stop"]:
            self.stopping_since = _time.time()
            stop_now("maintenance auto-stop", "🛠️ Maintenance time is up - stopping the VM.")
            return
        if t >= st["stop"] - timedelta(minutes=RCFG.warn_minutes) and key not in self.warned:
            self.warned.add(key)
            ttl = (st["stop"] - t).total_seconds() + 60
            row = [btn("+1 h", "fx", ttl)] if st["stop"] < st["max"] else []
            telegram(f"🛠️ <b>Maintenance VM stops at {rules.fmt_hm(st['stop'])}</b>",
                     [row + [btn("Stop now", "sa", ttl), btn("Cancel stop", "fc", ttl)]])


# ------------------------------------------------------------------ Pub/Sub --
def pull(sub: str) -> list:
    """Short poll (returns at once). About 1 KB per call: far inside the Pub/Sub free tier."""
    res = gapi(f"https://pubsub.googleapis.com/v1/{sub}:pull", {"maxMessages": 10, "returnImmediately": True})
    msgs = res.get("receivedMessages", [])
    if msgs:
        gapi(f"https://pubsub.googleapis.com/v1/{sub}:acknowledge", {"ackIds": [m["ackId"] for m in msgs]})
    out = []
    for m in msgs:
        try:
            out.append(json.loads(base64.b64decode(m["message"].get("data", "")).decode()))
        except Exception:  # noqa: BLE001
            continue
    return out


def run() -> int:
    sub = CONF.get("CMD_SUBSCRIPTION") or ""
    timers = Timers()
    print(f"agent up, subscription {sub or '(none: commands disabled, timers only)'}")
    errors = 0
    while True:
        try:
            timers.tick()
            for msg in (pull(sub) if sub else []):
                if _time.time() - float(msg.get("ts") or 0) > MSG_MAX_AGE:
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


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "force-active":
        try:
            sys.exit(0 if force_active() else 1)
        except Exception:  # noqa: BLE001
            sys.exit(1)
    sys.exit(run())
