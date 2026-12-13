#!/bin/bash
# Daily watchlist pipeline for the previous trading day (started by stack-pipeline.timer, or by the
# startup script as a catch-up when the VM booted after the timer time).
# Success: state/plan_ready_<today> (tradelog's executor waits for it) + a Telegram summary.
# Failure: Telegram alert. Either way a status object for the off-VM monitor.
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)

exec 9>/run/stack-pipeline.lock
flock -n 9 || { log "pipeline already running"; exit 0; }
if [ -f "$STATE_DIR/plan_ready_$TODAY" ]; then log "plan_ready_$TODAY exists: nothing to do"; exit 0; fi

# wait for the boot script (it deploys code, writes secrets and builds the images)
for _ in $(seq 1 90); do [ -f "$BOOT_DONE" ] && break; sleep 20; done
[ -f "$BOOT_DONE" ] || log "boot script still not done after 30 min; starting anyway"

PREV=$(python3 "$TRADING_DAY_PY" --market-data "$MARKET_DATA" --previous)
if [ -z "$PREV" ]; then
  log "could not work out the previous trading day"
  tg "🚨 Pipeline NOT run on $TODAY: could not work out the previous trading day (check reference/holidays in the data bucket)."
  status_put pipeline_failed "no previous trading day"
  exit 1
fi
START=$(date +%s)
log "running the pipeline for $PREV"
tg "▶️ Pipeline started $(now_hm) for $PREV (usually 40 min to 3 h)."
status_put pipeline_started "$PREV"

stack --profile jobs run --rm pipeline --date "$PREV"
rc=$?
MIN=$(( ($(date +%s) - START) / 60 ))

if [ $rc -eq 0 ]; then
  mkdir -p "$STATE_DIR"
  touch "$STATE_DIR/plan_ready_$TODAY"
  log "pipeline finished in $MIN min; plan_ready_$TODAY written"
  PLAN=$MARKET_DATA/$PREV/trade_plan.csv
  summary=$(python3 - "$PLAN" <<'PY' 2>/dev/null
import csv, sys
from collections import Counter
try:
    rows = list(csv.DictReader(open(sys.argv[1], encoding="utf-8")))
except OSError:
    print("trade_plan.csv not found"); sys.exit()
c = Counter((r.get("action") or "?").strip() for r in rows)
print(f"{len(rows)} rows: " + ", ".join(f"{k} {v}" for k, v in c.most_common()))
PY
)
  late=""
  [[ "$(now_hm)" > "09:14" ]] && late=$'\n'"⚠️ Finished after 09:15: entries are still capped by max_buy."
  tg "✅ Pipeline done $(now_hm) for $PREV in $MIN min.
Plan: ${summary:-?}
Paper calls follow from tradelog.$late"
  status_put pipeline_ok "$PREV $MIN min"
else
  log "pipeline failed (exit $rc) after $MIN min"
  tg "🚨 Pipeline FAILED $(now_hm) for $PREV (exit $rc, after $MIN min). No fresh trade plan today; open positions are still managed.
Log: sudo journalctl -u stack-pipeline -n 100
Rerun: sudo systemctl start --no-block stack-pipeline"
  status_put pipeline_failed "$PREV exit $rc"
  exit "$rc"
fi
