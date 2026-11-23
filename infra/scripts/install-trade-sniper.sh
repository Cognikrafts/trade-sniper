#!/usr/bin/env bash
# =============================================================================
# Install / update the trade_sniper code (nse_data + agent_trader)
# next to OpenAlgo on the same VM.
#
#   sudo /opt/openalgo-ops/install-trade-sniper.sh            install or update
#
# * code:  private GitHub repo (config: trade_sniper_repo / trade_sniper_ref),
#          cloned to /opt/trade_sniper with a read-only deploy key from Secret
#          Manager (secret: github_deploy_key_secret). Owned by root, read-only
#          for the service users.
# * nse_data: system user "nse_data", venv /opt/trade_sniper/nse_data/.venv (uv),
#          data /var/lib/nse_data, config /etc/trade-sniper/nse_data.yaml,
#          holidays from Terraform (nse_holidays), Telegram via /run/trade-sniper/nse_data.env
#          timers: nse-data-tick.timer (every N min, 08:05-17:25 Mon-Fri)
#                  nse-data-refdata.timer (nse_data_refdata_times; retries failed datasets)
# * agent_trader: system user "agent_trader", /var/lib/agent_trader, venv, agent_trader.service
#          enabled; orders only when ORDERS_ENABLED=true (start: false = shadow, then PAPER via Analyzer).
#
# Safe to re-run: existing data in /var/lib/* is never touched.
# =============================================================================
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }

OPS=/opt/openalgo-ops
SRC=/opt/trade_sniper
ETC=/etc/trade-sniper
cfg() { python3 -c "import json;v=json.load(open('$OPS/config.json')).get('$1','');print(' '.join(v) if isinstance(v,list) else v)"; }

REPO=$(cfg trade_sniper_repo)
REF=$(cfg trade_sniper_ref)
TZ_NAME=$(cfg timezone)
TICK_MIN=$(cfg nse_data_tick_interval_min)
REFDATA_TIMES=$(cfg nse_data_refdata_times)
MEM_MAX=$(cfg nse_data_memory_max)
[[ -n "$REPO" ]] || { echo "trade_sniper_repo is empty in terraform.tfvars - nothing to install"; exit 1; }

# --- uv (system-wide, root-owned) ----------------------------------------------
if [[ ! -x /usr/local/bin/uv ]]; then
  echo ">> installing uv to /usr/local/bin"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
UV=/usr/local/bin/uv

# --- users -----------------------------------------------------------------------
for u in nse_data agent_trader; do
  id "$u" >/dev/null 2>&1 || useradd --system --home-dir /var/lib/$u --create-home --shell /usr/sbin/nologin "$u"
  install -d -o "$u" -g "$u" -m 750 /var/lib/$u
done
install -d -o nse_data -g nse_data -m 750 /var/lib/nse_data/raw /var/lib/nse_data/refdata /var/lib/nse_data/logs
# agent_trader will read nse_data's reference snapshots (read-only)
usermod -aG nse_data agent_trader
install -d -m 755 "$ETC"

# --- deploy key + code -----------------------------------------------------------
KEY=/root/.ssh/trade_sniper_deploy_key
install -d -m 700 /root/.ssh
python3 "$OPS/oa_ops.py" deploy-key "$KEY"
ssh-keygen -F github.com >/dev/null 2>&1 || ssh-keyscan -t ed25519 github.com >> /root/.ssh/known_hosts 2>/dev/null
export GIT_SSH_COMMAND="ssh -i $KEY -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes"

if [[ ! -d $SRC/.git ]]; then
  echo ">> cloning $REPO ($REF)"
  git clone --filter=blob:none --branch "$REF" "$REPO" "$SRC"
else
  echo ">> updating $SRC to $REF"
  git -C "$SRC" fetch --prune origin
  git -C "$SRC" checkout -q "$REF"
  git -C "$SRC" reset -q --hard "origin/$REF" 2>/dev/null || git -C "$SRC" reset -q --hard "$REF"
fi
chown -R root:root "$SRC"
chmod -R go-w "$SRC"
echo "   at $(git -C "$SRC" log -1 --format='%h %s')"

# --- nse_data venv -----------------------------------------------------------------
ND=$SRC/nse_data
echo ">> nse_data: python env"
UV_PYTHON_INSTALL_DIR=/opt/uv-python $UV venv --quiet --allow-existing --python 3.12 "$ND/.venv"
UV_PYTHON_INSTALL_DIR=/opt/uv-python $UV pip install --quiet --python "$ND/.venv/bin/python" -r "$ND/requirements-vm.txt"
chmod -R a+rX "$ND/.venv" /opt/uv-python 2>/dev/null || true

# --- nse_data config + holidays ------------------------------------------------------
if [[ ! -f $ETC/nse_data.yaml ]]; then
  echo ">> writing $ETC/nse_data.yaml (from nse_data/config.vm.yaml)"
  install -m 644 "$ND/config.vm.yaml" "$ETC/nse_data.yaml"
else
  echo ">> keeping existing $ETC/nse_data.yaml"
fi
python3 - "$OPS/config.json" "$ETC/holidays.csv" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
rows = sorted(set(cfg.get("nse_holidays") or []))
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    fh.write("date,description\n")
    for d in rows:
        fh.write(f"{d},NSE holiday (terraform nse_holidays)\n")
print(f"   holidays.csv: {len(rows)} dates")
PY
chmod 644 "$ETC/holidays.csv"

# Telegram token for nse_data alerts (tmpfs, rewritten every boot by startup.sh)
python3 "$OPS/oa_ops.py" nse-data-env || true

# --- nse_data systemd units ---------------------------------------------------------
common_service() {   # $1 = description, $2 = args
cat <<EOF
[Unit]
Description=$1
After=network-online.target
Wants=network-online.target

[Service]
Type=oneshot
User=nse_data
Group=nse_data
WorkingDirectory=/var/lib/nse_data
Environment=PYTHONUNBUFFERED=1 OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1
EnvironmentFile=-/run/trade-sniper/nse_data.env
ExecStart=$ND/.venv/bin/python -m pipeline.cli --config $ETC/nse_data.yaml $2
Environment=PYTHONPATH=$ND
MemoryMax=$MEM_MAX
CPUQuota=100%
Nice=10
TimeoutStartSec=25min
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/nse_data
EOF
}

common_service "nse_data: results pipeline tick" "tick" > /etc/systemd/system/nse-data-tick.service
cat > /etc/systemd/system/nse-data-tick.timer <<EOF
[Unit]
Description=nse_data results tick every ${TICK_MIN} min while the VM is up

[Timer]
OnCalendar=Mon..Fri *-*-* 08..16:00/${TICK_MIN}:00 ${TZ_NAME}
OnCalendar=Mon..Fri *-*-* 17:00..25/${TICK_MIN}:00 ${TZ_NAME}
Persistent=false
AccuracySec=30s

[Install]
WantedBy=timers.target
EOF

common_service "nse_data: daily reference-data snapshot" "refdata" > /etc/systemd/system/nse-data-refdata.service
{
  echo "[Unit]"
  echo "Description=nse_data reference snapshot (before agent_trader PLAN; retries failed datasets)"
  echo
  echo "[Timer]"
  for t in $REFDATA_TIMES; do
    echo "OnCalendar=Mon..Fri *-*-* ${t}:00 ${TZ_NAME}"
  done
  echo "Persistent=true"
  echo "AccuracySec=1s"
  echo
  echo "[Install]"
  echo "WantedBy=timers.target"
} > /etc/systemd/system/nse-data-refdata.timer

# one-time DB init (idempotent)
sudo -u nse_data -H env PYTHONPATH="$ND" "$ND/.venv/bin/python" -m pipeline.cli --config "$ETC/nse_data.yaml" init

# --- agent_trader (all agents; orders only when ORDERS_ENABLED=true in agent_trader.env) -------------
AT=$SRC/agent_trader
echo ">> agent_trader: python env"
UV_PYTHON_INSTALL_DIR=/opt/uv-python $UV venv --quiet --allow-existing --python 3.12 "$AT/.venv"
UV_PYTHON_INSTALL_DIR=/opt/uv-python $UV pip install --quiet --python "$AT/.venv/bin/python" -r "$AT/requirements.txt"
chmod -R a+rX "$AT/.venv" 2>/dev/null || true

cat > /etc/systemd/system/agent_trader.service <<EOF
[Unit]
Description=agent_trader (RULEBOOK-IN v1.0 rule engine via OpenAlgo)
After=network-online.target openalgo.service
Wants=network-online.target

[Service]
User=agent_trader
Group=agent_trader
WorkingDirectory=/var/lib/agent_trader
Environment=PYTHONUNBUFFERED=1 PYTHONPATH=$AT
EnvironmentFile=$ETC/agent_trader.env
ExecStart=$AT/.venv/bin/python -m agent_trader.main
Restart=always
RestartSec=15
MemoryMax=512M
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ReadWritePaths=/var/lib/agent_trader

[Install]
WantedBy=multi-user.target
EOF

if [[ ! -f $ETC/agent_trader.env ]]; then
cat > "$ETC/agent_trader.env" <<EOF
# agent_trader settings (non-secret). Secrets are read from Secret Manager by name.
MODE=PAPER
BROKER=openalgo
DATA_DIR=/var/lib/agent_trader
OPENALGO_URL=http://127.0.0.1:5000
WATCHLIST_SOURCE=gcs
WATCHLIST_BUCKET=$(cfg watchlist_bucket)
NSE_DATA_REFDATA_DIR=/var/lib/nse_data/refdata
HOLIDAYS_FILE=$ETC/holidays.csv
GCP_PROJECT=$(cfg project_id)
OPENALGO_API_KEY_SECRET=$(cfg openalgo_api_secret)
TELEGRAM_BOT_TOKEN_SECRET=$(cfg telegram_secret)
TELEGRAM_CHAT_ID=$(cfg telegram_chat_id)
# Orders: false = shadow (plans + risk review, nothing sent). Set true for PAPER trading with
# OpenAlgo in Analyzer mode (agent_trader refuses to send if Analyzer is off while MODE=PAPER).
ORDERS_ENABLED=false
# Phase 8 (optional): Claude on Vertex AI - enable the model in Model Garden first.
CLAUDE_ENABLED=false
CLAUDE_MODEL=claude-sonnet-4-5
CLAUDE_REGION=global
EOF
else
  echo ">> keeping existing $ETC/agent_trader.env"
fi
chmod 644 "$ETC/agent_trader.env"

# owner CLI wrapper:  sudo agent-trader status | pause "why" | resume --yes | watchlist | report ...
cat > /usr/local/bin/agent-trader <<EOF
#!/usr/bin/env bash
[[ \$EUID -eq 0 ]] || exec sudo "\$0" "\$@"
set -a; . $ETC/agent_trader.env; set +a
exec runuser -u agent_trader -- env PYTHONPATH=$AT \\
  MODE="\$MODE" BROKER="\$BROKER" DATA_DIR="\$DATA_DIR" OPENALGO_URL="\$OPENALGO_URL" \\
  WATCHLIST_SOURCE="\$WATCHLIST_SOURCE" WATCHLIST_BUCKET="\$WATCHLIST_BUCKET" \\
  NSE_DATA_REFDATA_DIR="\$NSE_DATA_REFDATA_DIR" HOLIDAYS_FILE="\$HOLIDAYS_FILE" GCP_PROJECT="\$GCP_PROJECT" \\
  OPENALGO_API_KEY_SECRET="\$OPENALGO_API_KEY_SECRET" TELEGRAM_BOT_TOKEN_SECRET="\$TELEGRAM_BOT_TOKEN_SECRET" \\
  TELEGRAM_CHAT_ID="\$TELEGRAM_CHAT_ID" ORDERS_ENABLED="\$ORDERS_ENABLED" CLAUDE_ENABLED="\$CLAUDE_ENABLED" \\
  CLAUDE_MODEL="\$CLAUDE_MODEL" CLAUDE_REGION="\$CLAUDE_REGION" $AT/.venv/bin/python -m agent_trader.cli "\$@"
EOF
chmod 755 /usr/local/bin/agent-trader
# one-time DB init (idempotent): CONTROL starts PAUSED
/usr/local/bin/agent-trader init || echo "agent_trader init failed - see: sudo agent-trader status"
systemctl daemon-reload
systemctl enable --now nse-data-tick.timer nse-data-refdata.timer
systemctl enable agent_trader.service
systemctl restart agent_trader.service
touch /var/lib/trade-sniper-installed.done

echo
systemctl list-timers --no-pager 'nse-data-*' || true
cat <<TXT

Done.
  nse_data smoke test (fetches from NSE, writes nothing):
      sudo -u nse_data env PYTHONPATH=$ND $ND/.venv/bin/python -m pipeline.cli --config $ETC/nse_data.yaml refdata --dry-run
  run now:     sudo systemctl start nse-data-refdata.service nse-data-tick.service
  logs:        sudo journalctl -u nse-data-refdata -u nse-data-tick -n 100
  status:      sudo -u nse_data env PYTHONPATH=$ND $ND/.venv/bin/python -m pipeline.cli --config $ETC/nse_data.yaml refdata-status
  agent_trader:  sudo journalctl -fu agent_trader      (ORDERS_ENABLED=false: shadow, plans only)
      cli:       sudo agent-trader status | watchlist | report | incidents
      CONTROL starts PAUSED. When paper trading starts:  sudo agent-trader resume --yes
TXT
