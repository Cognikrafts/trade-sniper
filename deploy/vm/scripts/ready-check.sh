#!/bin/bash
# Pre-market report (stack-ready.timer, default 09:05): is everything set for 09:15?
# One Telegram message with a ✅/❌ per item; the headline says READY or what is missing.
# Also writes gs://<data bucket>/status/<date>/ready, which the off-VM monitor checks.
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)
H=$(health_json)
missing=()

# pipeline
if [ -f "$STATE_DIR/plan_ready_$TODAY" ]; then
  pipe="✅ plan ready"
elif systemctl is-active --quiet stack-pipeline.service; then
  since=$(systemctl show stack-pipeline.service -p ActiveEnterTimestamp --value | awk '{print $3}' | cut -c1-5)
  pipe="⏳ still running (since ${since:-?}); calls follow when it finishes"
  missing+=("pipeline")
else
  pipe="❌ no plan today (sudo journalctl -u stack-pipeline -n 100)"
  missing+=("pipeline")
fi

if [ -z "$H" ]; then
  tg "🚨 Pre-market check $(now_hm): tradelog is NOT answering.
Pipeline: $pipe
Containers: $(bad_containers || true)
SSH in and run: sudo stack ps ; sudo stack logs --tail 50 backend"
  status_put ready "down"
  exit 1
fi

calls=$(jget "$H" calls_sent)
kite=$(jget "$H" kite.connected)
oa=$(jget "$H" openalgo)
oa_conn=$(jget "$H" openalgo.broker_connected)
oa_an=$(jget "$H" openalgo.analyzer)
paper_only=$(jget "$H" paper_only)
plans=$(jget "$H" paper_plans)
bad=$(bad_containers)

[ "$kite" = "true" ] || missing+=("Kite login (tradelog)")
if [ -n "$oa" ]; then
  [ "$oa_conn" = "true" ] || missing+=("OpenAlgo Zerodha login")
  [ "$oa_an" = "true" ] || missing+=("OpenAlgo Analyzer mode")
else
  missing+=("OPENALGO_API_KEY")
fi
[ "$paper_only" = "true" ] || missing+=("PAPER_ONLY=true")
[ -n "$bad" ] && missing+=("containers")

if [ ${#missing[@]} -eq 0 ]; then
  head="✅ READY for 09:15"
else
  head="⚠️ NOT ready: $(IFS=,; echo "${missing[*]}" | sed 's/,/, /g')"
fi

tg "$head ($(now_hm))
Pipeline: $pipe
Paper calls sent: $(yesno "$calls")
Kite (tradelog): $(yesno "$kite")
OpenAlgo login: $(yesno "$oa_conn") · Analyzer: $([ "$oa_an" = "true" ] && echo "ON ✅" || echo "OFF ❌ (no paper orders)")
PAPER_ONLY: $(yesno "$paper_only")
Live paper plans: ${plans:-none}
Containers: ${bad:-✅ all running}$([ ${#missing[@]} -gt 0 ] && printf '\n\nFix: /login for the logins; Analyzer is the toggle in the OpenAlgo UI.')"

status_put ready "$(TZ=$TZ_NAME date -Is) missing=${missing[*]:-none}"
