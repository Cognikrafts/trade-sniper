#!/bin/bash
# Market-hours watchdog (stack-watchdog.timer: every 5 min, 09:15-15:35, Mon-Fri).
# Each problem is sent once, and a "recovered" message follows when it clears:
#   containers down/unhealthy · tradelog not answering · executor heartbeat stale (no SL/target checks!)
#   OpenAlgo logged out or Analyzer OFF · disk over 85% · memory nearly full
. /opt/stack/vm/scripts/lib.sh
HM=$(now_hm)
STALE_S=${WATCHDOG_STALE_SECONDS:-300}

bad=$(bad_containers)
if [ -n "$bad" ]; then
  alert_once containers "🚨 $HM containers not running/healthy: $bad
Docker restarts them; if this stays: sudo stack ps ; sudo stack logs --tail 50 <name>"
else
  recovered containers "✅ $HM all containers running again."
fi

H=$(health_json)
if [ -z "$H" ]; then
  alert_once backend "🚨 $HM tradelog is not answering: the paper executor is NOT managing stop-losses/targets.
Try: sudo stack restart backend"
  exit 0
fi
recovered backend "✅ $HM tradelog answering again."

# executor heartbeat: only meaningful once the 09:15 ticks have started
if [[ "$HM" > "09:19" && "$HM" < "15:31" ]] && [ -n "$(jget "$H" openalgo)" ]; then
  age=$(jget "$H" executor_heartbeat_age_s)
  age=${age%.*}
  if [ -z "$age" ] || [ "$age" -gt "$STALE_S" ]; then
    alert_once heartbeat "🚨 $HM paper executor has not ticked for ${age:-ever} s: open positions are not being watched.
Check: sudo stack logs --tail 100 backend | grep -i tick"
  else
    recovered heartbeat "✅ $HM paper executor ticking again."
  fi
fi

oa=$(jget "$H" openalgo)
if [ -n "$oa" ]; then
  if [ "$(jget "$H" openalgo.broker_connected)" != "true" ]; then
    alert_once oa_login "⚠️ $HM OpenAlgo has no Zerodha session: no prices, no paper orders. Log in again (/login)."
  else
    recovered oa_login "✅ $HM OpenAlgo Zerodha session back."
  fi
  if [ "$(jget "$H" openalgo.analyzer)" != "true" ]; then
    alert_once oa_analyzer "🛑 $HM OpenAlgo Analyzer mode is OFF: paper orders are blocked (no real orders are sent). Turn it ON in the OpenAlgo UI."
  else
    recovered oa_analyzer "✅ $HM Analyzer mode ON again."
  fi
fi

for fs in / "$DATA"; do
  p=$(disk_pct "$fs")
  key=disk_$(echo "$fs" | tr -c 'a-z' '_')
  if [ -n "$p" ] && [ "$p" -ge 85 ]; then
    alert_once "$key" "⚠️ $HM disk $fs is ${p}% full. Free space: sudo docker system prune -f ; check /srv/data/tradelog/backups"
  fi
done

mem=$(awk '/MemAvailable/ {a=$2} /MemTotal/ {t=$2} END {if (t) print int(100 - a * 100 / t)}' /proc/meminfo)
if [ -n "$mem" ] && [ "$mem" -ge 95 ]; then
  alert_once memory "⚠️ $HM memory ${mem}% used (pipeline still running?). Watch for container restarts."
fi
exit 0
