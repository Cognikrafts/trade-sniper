#!/bin/bash
# Afternoon refresh of the IPO step (started by stack-ipo.timer). tradelog reads the result and sends the
# "last day to apply" message itself; without it, tradelog uses the morning figures and says so.
. /opt/stack/vm/scripts/lib.sh

# The pipeline's bucket pull must not run while the main run is writing files. Only a check: the lock is not held,
# so a catch-up run can still start.
if ! flock -n /run/stack-pipeline.lock true; then
  log "the main pipeline is still running and ends with its own IPO step: nothing to do"
  exit 0
fi

PREV=$(python3 "$TRADING_DAY_PY" --market-data "$MARKET_DATA" --previous)
[ -n "$PREV" ] || { log "could not work out the previous trading day"; exit 1; }
stack --profile jobs run --rm pipeline --only ipo --date "$PREV" --skip-bootstrap
