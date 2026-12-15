#!/bin/sh
# Manual backup from the host: ./scripts/backup-now.sh
set -e
cd "$(dirname "$0")/.."
# read only what is needed; tolerate Windows (CRLF) line endings and quotes in .env
envval() { grep -E "^$1=" ./.env | tail -1 | cut -d= -f2- | tr -d '\r"'"'"; }
POSTGRES_USER=$(envval POSTGRES_USER); POSTGRES_DB=$(envval POSTGRES_DB)
TS=$(date +%Y%m%d_%H%M%S)
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner | gzip > "data/backups/manual_${TS}.sql.gz"
echo "Saved data/backups/manual_${TS}.sql.gz"
