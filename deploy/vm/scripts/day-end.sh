#!/bin/bash
# After the day's ledger (started by stack-day-end.timer): wait for tradelog's day_done marker,
# back up the DB, push ledger + outcomes + backups to the data bucket, clean Docker, power off.
# One Telegram summary at the end. Keep the VM on today:  sudo touch /srv/data/.no-auto-stop
# Also run by the control-bot agent for an early stop (/stop "Day-end & stop", /autostop):
#   DAY_END_WAIT_MINUTES=0 STOP_LABEL="<reason>" day-end.sh   -> no waiting, always powers off.
WAIT_OVERRIDE=${DAY_END_WAIT_MINUTES-} # from the caller; /etc/stack.conf (read by lib.sh) would override it
STOP_LABEL=${STOP_LABEL-}
. /opt/stack/vm/scripts/lib.sh
TODAY=$(today)
MARKER=$STATE_DIR/day_done_$TODAY
WAIT=${WAIT_OVERRIDE:-${DAY_END_WAIT_MINUTES:-60}}
B=gs://$DATA_BUCKET
ok() { echo "✅"; }
r_ledger="–"; r_outcomes="–"; r_db="❌"; r_oa="–"

waited=0
while [ ! -f "$MARKER" ] && [ "$waited" -lt "$WAIT" ]; do sleep 60; waited=$((waited + 1)); done
if [ -f "$MARKER" ]; then
  log "marker found after $waited min"; r_marker="✅"
else
  log "no marker after $WAIT min; continuing anyway"; r_marker="❌ (no day_done after $WAIT min: ledger may be missing)"
fi

# 1. Postgres dump on the data disk, then a copy off the VM
if (cd "$STACK_DIR/tradelog" && COMPOSE_FILE="$STACK_DIR/vm/docker-compose.yml" sh scripts/backup-now.sh); then
  DUMP=$(ls -t "$DATA"/tradelog/backups/manual_*.sql.gz 2>/dev/null | head -1)
  if [ -n "$DUMP" ] && gcloud storage cp "$DUMP" "$B/backups/$TODAY/tradelog_db.sql.gz" --quiet; then
    r_db=$(ok)
    # keep the last 14 manual dumps on the disk (nightly backups are pruned by the backup container)
    ls -t "$DATA"/tradelog/backups/manual_*.sql.gz 2>/dev/null | tail -n +15 | xargs -r rm -f
  else
    r_db="⚠️ dump made, upload failed"
  fi
else
  log "backup failed"
fi

# 2. OpenAlgo's SQLite databases (stopped briefly so the copy is consistent)
if [ -d "$DATA/openalgo/db" ]; then
  stack stop openalgo >/dev/null 2>&1
  extra=""; [ -f "$DATA/openalgo/generated.env" ] && extra="generated.env" # FERNET_SALT etc.: needed to read db/
  if tar -czf /tmp/openalgo_db.tgz -C "$DATA/openalgo" db keys $extra 2>/dev/null &&
     gcloud storage cp /tmp/openalgo_db.tgz "$B/backups/$TODAY/openalgo_db.tgz" --quiet; then
    r_oa=$(ok)
  else
    r_oa="❌"
  fi
  rm -f /tmp/openalgo_db.tgz
  [ -f "$NO_AUTO_STOP" ] && stack start openalgo >/dev/null 2>&1
fi

# 3. ledger + paper outcomes
LEDGER=$DATA/tradelog/ledger
if [ -d "$LEDGER/$TODAY" ]; then
  gcloud storage rsync --recursive "$LEDGER/$TODAY" "$B/ledger/$TODAY" --quiet && r_ledger=$(ok) || r_ledger="❌"
else
  r_ledger="❌ no ledger folder"
fi
if [ -f "$LEDGER/paper_outcomes.csv" ]; then
  gcloud storage cp "$LEDGER/paper_outcomes.csv" "$B/market_data/trade_model/paper_outcomes.csv" --quiet &&
    r_outcomes=$(ok) || r_outcomes="❌"
else
  r_outcomes="none yet"
fi

# 4. Docker clean-up: dangling images every day, old build cache weekly (keeps the boot disk from filling)
docker image prune -f >/dev/null 2>&1
[ "$(TZ=$TZ_NAME date +%u)" = 5 ] && docker builder prune -f --filter until=168h >/dev/null 2>&1

stay=""
if [ -z "$STOP_LABEL" ]; then
  [ -f "$NO_AUTO_STOP" ] && stay=$'\n'"🟡 Stay-on marker present: VM stays ON (billing continues)."
  force_active && stay=$'\n'"🛠️ Maintenance session (/start force) running: VM stays ON until its auto-stop."
fi
tg "🌙 Day-end $TODAY $(now_hm)
Ledger marker: $r_marker
Ledger → bucket: $r_ledger
Paper outcomes → bucket: $r_outcomes
DB backup → bucket: $r_db
OpenAlgo DB → bucket: $r_oa
Disk: boot $(disk_pct /)% · data $(disk_pct "$DATA")%$stay"
status_put day_end "marker=$([ -f "$MARKER" ] && echo yes || echo no) ledger=$r_ledger db=$r_db"

if [ -z "$STOP_LABEL" ]; then
  if [ -f "$NO_AUTO_STOP" ]; then log "$NO_AUTO_STOP exists: staying on"; exit 0; fi
  if force_active; then log "maintenance session active: staying on"; exit 0; fi
fi
log "powering off"
echo "${STOP_LABEL:-day-end}" > $STOP_REASON
systemctl poweroff
