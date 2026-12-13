#!/bin/bash
# Shared helpers for the stack scripts. Source it:  . /opt/stack/vm/scripts/lib.sh
# Settings come from /etc/stack.conf (written by the startup script).
[ -r /etc/stack.conf ] && . /etc/stack.conf
STACK_DIR=${STACK_DIR:-/opt/stack}
DATA=${DATA:-/srv/data}
TZ_NAME=${TZ_NAME:-Asia/Kolkata}
TRADELOG_ENV=$STACK_DIR/vm/tradelog.env
MARKET_DATA=$DATA/watchlist/market_data
STATE_DIR=$DATA/tradelog/state
TRADING_DAY_PY=$STACK_DIR/watchlist_pipeline/tools/trading_day.py
NO_AUTO_STOP=$DATA/.no-auto-stop
STOP_REASON=/run/stack-stop-reason # /run is emptied at every boot
BOOT_DONE=/run/stack-boot-done
ALERTS=/run/stack-alerts
HEALTH_URL=http://127.0.0.1:${APP_PORT:-8080}/api/health/detail

today() { TZ=$TZ_NAME date +%F; }
now_hm() { TZ=$TZ_NAME date +%H:%M; }
log() { echo "[stack] $*"; }

# Value of KEY from an env file (no sourcing: values may hold odd characters).
envval() { # envval FILE KEY
  grep -m1 "^$2=" "$1" 2>/dev/null | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']\s*$//' | tr -d '\r'
}

# Telegram message from the tradelog bot (plain text, may span lines). Never fails the caller.
tg() {
  local token chat
  token=$(envval "$TRADELOG_ENV" TELEGRAM_BOT_TOKEN)
  chat=$(envval "$TRADELOG_ENV" TELEGRAM_CHAT_ID)
  if [ -z "$token" ] || [ -z "$chat" ]; then log "telegram not configured: $*"; return 0; fi
  # the URL (with the token) goes through stdin, so it never shows up in the process list
  curl -sS -m 20 -o /dev/null -K - --data-urlencode "chat_id=$chat" --data-urlencode "text=$*" \
    --data-urlencode "disable_web_page_preview=true" \
    <<< "url = \"https://api.telegram.org/bot$token/sendMessage\"" || log "telegram send failed"
  return 0
}

# Alert once per boot per key; `recovered KEY msg` sends msg only if KEY had alerted.
alert_once() { # alert_once KEY MESSAGE
  mkdir -p $ALERTS
  [ -e "$ALERTS/$1" ] && return 0
  echo "$(now_hm)" > "$ALERTS/$1"
  tg "$2"
}
recovered() { # recovered KEY MESSAGE
  [ -e "$ALERTS/$1" ] || return 0
  rm -f "$ALERTS/$1"
  tg "$2"
}

# Small status object for the off-VM monitor: gs://<data bucket>/status/<date>/<name>
# (the cloud function reads these to tell "VM silent" from "VM fine"). Best effort.
status_put() { # status_put NAME [TEXT]
  [ -n "${DATA_BUCKET:-}" ] || return 0
  printf '%s\n' "${2:-$(TZ=$TZ_NAME date -Is)}" |
    timeout 30 gcloud storage cp - "gs://$DATA_BUCKET/status/$(today)/$1" --quiet >/dev/null 2>&1 ||
    log "status_put $1 failed"
  return 0
}

# tradelog's /api/health/detail as JSON, or empty if the backend does not answer.
health_json() { curl -fsS -m 25 "$HEALTH_URL" 2>/dev/null; }

# jget JSON PATH -> value at a dotted path ("openalgo.analyzer"), "" if missing. Uses plain python3.
jget() {
  J="$1" python3 -c '
import json, os, sys
try:
    v = json.loads(os.environ["J"])
except Exception:
    sys.exit(0)
for k in sys.argv[1].split("."):
    v = v.get(k) if isinstance(v, dict) else None
if isinstance(v, dict):
    v = ", ".join(f"{k} {x}" for k, x in v.items()) if all(not isinstance(x, dict) for x in v.values()) else "set"
print("" if v is None else (str(v).lower() if isinstance(v, bool) else v))
' "$2" 2>/dev/null || true
}

yesno() { [ "$1" = "true" ] && echo "✅" || echo "❌"; }

# Containers of the stack that are not running or not healthy ("" = all fine).
bad_containers() {
  docker compose -f "$STACK_DIR/vm/docker-compose.yml" ps -a --format '{{.Service}} {{.State}} {{.Health}}' 2>/dev/null |
    awk '$1 != "pipeline" && ($2 != "running" || $3 == "unhealthy") {printf "%s(%s%s) ", $1, $2, ($3 != "" ? "/" $3 : "")}'
}

# Use % of the filesystem holding PATH.
disk_pct() { df -P "$1" 2>/dev/null | awk 'NR==2 {gsub("%","",$5); print $5}'; }

# Maintenance session started with the control bot's /start force (instance metadata, read live)?
force_active() { python3 "$STACK_DIR/vm/agent/agent.py" force-active 2>/dev/null; }

# compose project of /opt/stack/vm
stack() { docker compose -f "$STACK_DIR/vm/docker-compose.yml" "$@"; }
