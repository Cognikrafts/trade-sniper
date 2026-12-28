#!/bin/bash
# The CPR recommendation list (cpr_markov_rl_pipeline, paper trading only), after the watchlist pipeline.
# Started by stack-cpr.timer, or by the startup script when the VM booted late. By hand:
#   sudo systemctl start --no-block stack-cpr        (log: sudo journalctl -u stack-cpr -n 100)
# It only reads the watchlist's results, and nothing waits for it: when it fails, the plan and the paper trading of
# the day go on as always. It never runs next to the watchlist pipeline, stops after RUN_MAX, and does not start on
# a disk that is getting full. Its data: /srv/data/cpr and gs://<data bucket>/cpr/.
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)
CPR=$DATA/cpr
SHORT=$CPR/data/recommendations/cpr_short.txt
WAIT_UNTIL=${CPR_WAIT_UNTIL:-08:15}   # no watchlist run in sight: it stops waiting then ...
WAIT_MIN=${CPR_WAIT_MIN:-60}          # ... but not before this many minutes (a VM that booted late)
WAIT_MAX=${CPR_WAIT_MAX:-240}         # the watchlist is still running after this many minutes: no list today
RUN_MAX=${CPR_RUN_MAX:-45m}
DISK_MAX=${CPR_DISK_MAX:-85}          # percent
cpr() { timeout -k 30 "$1" docker compose -f "$STACK_DIR/vm/docker-compose.cpr.yml" "${@:2}"; }

not_made() { # not_made REASON
  log "cpr not made: $1"
  tg "⚠️ CPR list NOT made $(now_hm): $1. The watchlist plan is not affected."
  status_put cpr_failed "$1"
  exit 1
}

exec 9>/run/stack-cpr.lock
flock -n 9 || { log "cpr already running"; exit 0; }
[ -f "$CPR/done_$TODAY" ] && { log "done_$TODAY exists: nothing to do"; exit 0; }

waited=0
watchlist=""
while [ -z "$watchlist" ]; do
  # a oneshot unit is "activating" for as long as its script runs
  state=$(systemctl show -p ActiveState --value stack-pipeline.service)
  if [ "$state" = activating ]; then
    [ $waited -lt "$WAIT_MAX" ] || not_made "the watchlist pipeline is still running"
  elif [ -f "$STATE_DIR/plan_ready_$TODAY" ]; then watchlist=ok
  elif [ "$state" = failed ]; then watchlist="failed today"
  elif [ $waited -ge "$WAIT_MIN" ] && [[ ! "$(now_hm)" < "$WAIT_UNTIL" ]]; then watchlist="had not run at $(now_hm)"
  fi
  [ -n "$watchlist" ] || { sleep 60; waited=$((waited + 1)); }
done
log "watchlist: $watchlist (waited $waited min)"

for fs in / "$DATA"; do
  used=$(disk_pct "$fs")
  [ "${used:-0}" -lt "$DISK_MAX" ] || not_made "disk $fs is ${used}% full"
done

START=$(date +%s)
mkdir -p "$CPR/data" "$CPR/market_data"
rm -f "$SHORT"
docker rm -f cpr-run >/dev/null 2>&1
# a build without changes takes a second; after a code change about two minutes
cpr 15m build -q cpr || log "image build failed: using the previous image"
cpr "$RUN_MAX" run --rm --name cpr-run cpr
rc=$?
docker rm -f cpr-run >/dev/null 2>&1   # still there only when the time limit ended it
MIN=$(( ($(date +%s) - START + 59) / 60 ))

note=""
[ "$watchlist" = ok ] || note=$'\n'"(made without today's watchlist run: $watchlist)"
if [ $rc -eq 0 ]; then
  rm -f "$CPR"/done_*
  touch "$CPR/done_$TODAY"
  tg "📋 CPR list $(now_hm) ($MIN min)
$(cat "$SHORT" 2>/dev/null)$note"
  status_put cpr_ok "$MIN min"
else
  why="exit $rc"
  [ $rc -eq 124 ] && why="stopped at the $RUN_MAX limit"
  [ $rc -eq 137 ] && why="killed: out of memory, or did not stop at the $RUN_MAX limit"
  log "cpr failed ($why) after $MIN min"
  tg "⚠️ CPR list NOT made $(now_hm) ($why). The watchlist plan is not affected.
$(cat "$SHORT" 2>/dev/null || echo "It stopped before the list step.")$note
Log: sudo journalctl -u stack-cpr -n 100
Rerun: sudo systemctl start --no-block stack-cpr"
  status_put cpr_failed "$why"
fi
exit $rc
