#!/bin/sh
# Manual backup from the host: ./scripts/backup-now.sh
set -e
cd "$(dirname "$0")/.."
. ./.env
TS=$(date +%Y%m%d_%H%M%S)
docker compose exec -T db pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner | gzip > "data/backups/manual_${TS}.sql.gz"
echo "Saved data/backups/manual_${TS}.sql.gz"
