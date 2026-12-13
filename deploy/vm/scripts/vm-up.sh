#!/bin/bash
# "VM up" Telegram report, sent at the end of every boot by the startup script.
# Waits up to 3 min for tradelog to answer, then reports what is running and what still needs you.
# Notes the startup script collected along the way are in /run/stack-boot-notes (one per line).
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)

H=""
for _ in $(seq 1 36); do
  H=$(health_json) && [ -n "$H" ] && break
  sleep 5
done

bad=$(bad_containers)
[ -n "$bad" ] && containers="⚠️ not running/healthy: $bad" || containers="✅ all running"
if [ -n "$H" ]; then
  backend="✅ answering"
  kite="$(yesno "$(jget "$H" kite.connected)")"
  oa_conn=$(jget "$H" openalgo.broker_connected)
  oa_an=$(jget "$H" openalgo.analyzer)
  if [ "$(jget "$H" openalgo)" = "" ]; then oa="not configured (OPENALGO_API_KEY empty)"
  else oa="login $(yesno "$oa_conn") · Analyzer $([ "$oa_an" = "true" ] && echo "ON ✅" || echo "OFF ❌")"; fi
  open=$(jget "$H" paper_plans)
else
  backend="❌ not answering (sudo stack logs backend)"
  kite="?"; oa="?"; open="?"
fi

ts_url=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))
except Exception: print("")' 2>/dev/null)
[ -n "$ts_url" ] && ts="✅ https://$ts_url (tradelog :8443)" || ts="❌ not connected (secret tailscale-authkey?)"

# code release (written by the startup script from the deploy bucket's releases/current)
code=$(python3 -c 'import json,sys
m = json.load(open(sys.argv[1]))
print("%s@%s (%s) %s" % (m.get("branch", "?"), m["short"], m.get("committed", "")[:10], m.get("subject", "")[:60]))' "$STACK_DIR/.release.json" 2>/dev/null)
[ -n "$code" ] || code="$(cut -c1-7 "$STACK_DIR/.release" 2>/dev/null || echo "?")"

disk_boot=$(disk_pct /)
disk_data=$(disk_pct "$DATA")
stay=""
force_active && stay=$'\n'"🛠️ Maintenance session (/start force): auto-stops on its own; /stop (control bot) when done."
[ -f "$NO_AUTO_STOP" ] && stay+=$'\n'"🟡 Stay-on marker present: the VM will NOT power itself off. Remove it when done."

notes=""
[ -s /run/stack-boot-notes ] && notes=$'\n\nNotes:\n'"$(sed 's/^/• /' /run/stack-boot-notes)"

PIPE_AT=$(systemctl show stack-pipeline.timer -p NextElapseUSecRealtime --value 2>/dev/null)
[ -f "$STATE_DIR/plan_ready_$TODAY" ] && pipe="✅ plan already ready" || pipe="runs ${PIPE_AT:-at the timer time}"

msg="🟢 VM up $(TZ=$TZ_NAME date '+%a %d %b %H:%M')
Containers: $containers
tradelog: $backend
Kite (tradelog): $kite
OpenAlgo (paper): $oa
Paper plans live: ${open:-none}
Pipeline: $pipe
Code: $code
Tailscale: $ts
Disk: boot ${disk_boot:-?}% · data ${disk_data:-?}%$stay$notes

Before 09:15: log in to both Kite apps (/login)."
tg "$msg"
status_put boot "$(TZ=$TZ_NAME date -Is) containers=${bad:-ok} backend=$([ -n "$H" ] && echo ok || echo down)"
