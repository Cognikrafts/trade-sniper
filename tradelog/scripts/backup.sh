#!/bin/sh
# Runs inside the backup sidecar. One compressed dump on start, then every 24h.
KEEP=${BACKUP_KEEP_DAYS:-30}
echo "[backup] sidecar started, keeping ${KEEP} days"
while true; do
  TS=$(date +%Y%m%d_%H%M)
  if pg_dump -h db -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner | gzip > "/backups/tradelog_${TS}.sql.gz.tmp"; then
    mv "/backups/tradelog_${TS}.sql.gz.tmp" "/backups/tradelog_${TS}.sql.gz"
    echo "[backup] ok tradelog_${TS}.sql.gz"
  else
    rm -f "/backups/tradelog_${TS}.sql.gz.tmp"
    echo "[backup] FAILED at ${TS}"
  fi
  find /backups -name 'tradelog_*.sql.gz' -mtime +"$KEEP" -delete
  sleep 86400
done
