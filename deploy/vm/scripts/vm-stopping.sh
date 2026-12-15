#!/bin/bash
# GCE shutdown script (every stop: day-end, holiday, schedule fallback, manual). GCE allows
# about 90 s; the metadata wrapper runs this under `timeout 25`, so keep it short.
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)
reason=$(cat $STOP_REASON 2>/dev/null)
if [ -z "$reason" ]; then
  hm=$(now_hm)
  if [ -n "${FALLBACK_STOP_TIME:-}" ] && [ "${hm:0:2}" = "${FALLBACK_STOP_TIME:0:2}" ]; then
    if [ -f "$NO_AUTO_STOP" ]; then
      reason="schedule fallback stop ($FALLBACK_STOP_TIME): stay-on marker was set, so day-end kept the VM on"
    else
      reason="schedule fallback stop ($FALLBACK_STOP_TIME): day-end did not power off earlier"
    fi
  else
    reason="manual stop or GCP maintenance"
  fi
fi
up=$(uptime -p 2>/dev/null | sed 's/^up //')
day="$([ -f "$STATE_DIR/day_done_$TODAY" ] && echo "day closed ✅" || echo "day NOT closed (no ledger marker)")"
case "$reason" in
  day-end*|NSE\ holiday*|telegram*|auto-stop*|maintenance*) icon="🔴" ;;
  *) icon="⚠️" ;;
esac
tg "$icon VM stopping $(TZ=$TZ_NAME date '+%a %d %b %H:%M')
Reason: $reason
Up for: ${up:-?} · $day"
status_put stopping "$(TZ=$TZ_NAME date -Is) $reason"
