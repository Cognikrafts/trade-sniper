#!/bin/sh
# Restore a dump into a fresh database: ./scripts/restore.sh data/backups/tradelog_YYYYMMDD_HHMM.sql.gz
# WARNING: replaces everything currently in the database.
set -e
[ -f "$1" ] || { echo "usage: $0 <backup.sql.gz>"; exit 1; }
cd "$(dirname "$0")/.."
. ./.env
printf "This will REPLACE the current database with %s. Type YES to continue: " "$1"; read ans
[ "$ans" = "YES" ] || { echo "Aborted"; exit 1; }
docker compose stop backend
docker compose exec -T db psql -U "$POSTGRES_USER" -d postgres -c "DROP DATABASE IF EXISTS $POSTGRES_DB;" -c "CREATE DATABASE $POSTGRES_DB;"
gunzip -c "$1" | docker compose exec -T db psql -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"
docker compose start backend
echo "Restored from $1"
