#!/usr/bin/env bash
# Runs as root when the VM is stopped (schedule, holiday or manual).
# Must finish quickly: GCP gives a standard VM ~90 s before a hard stop.

# Consistent copies of the SQLite databases (WAL-safe) before the disk snapshot.
# Previous copy is kept as .bak.1. Each backup is capped at 20 s.
for db in /var/lib/nse_data/pipeline.db /var/lib/agent_trader/agent_trader.sqlite; do
  [[ -f "$db" ]] || continue
  dir=$(dirname "$db")/backup
  mkdir -p "$dir"
  base=$(basename "$db")
  [[ -f "$dir/$base.bak" ]] && mv -f "$dir/$base.bak" "$dir/$base.bak.1"
  timeout 20 sqlite3 "$db" ".backup '$dir/$base.bak'" >> /var/log/openalgo-startup.log 2>&1 || true
  chown --reference="$db" "$dir" "$dir/$base.bak" 2>/dev/null || true
done

timeout 20 /usr/bin/python3 /opt/openalgo-ops/oa_ops.py stop >> /var/log/openalgo-startup.log 2>&1 || true
