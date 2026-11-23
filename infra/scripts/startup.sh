#!/usr/bin/env bash
# =============================================================================
# OpenAlgo VM startup script - runs as root on EVERY boot (Google guest agent).
#
#   every boot : refresh ops files from metadata, NSE-holiday check,
#                (re)write the trade-summary + Kite-login-reminder timers,
#                (re)start the Telegram agent, Telegram "VM up" message
#   first boot : OS prep (packages, swap, timezone, unattended upgrades)
#   optional   : auto-install OpenAlgo (auto_install_openalgo = true)
#
# Log: /var/log/openalgo-startup.log   (also in Cloud Logging / serial console)
# =============================================================================
set -uo pipefail

LOG=/var/log/openalgo-startup.log
exec > >(tee -a "$LOG") 2>&1
echo "===== startup $(date -Is) ====="

OPS=/opt/openalgo-ops
MD=http://metadata.google.internal/computeMetadata/v1/instance/attributes
mkdir -p "$OPS"
chmod 750 "$OPS"

md() { curl -fsS -H "Metadata-Flavor: Google" "$MD/$1"; }

# --- refresh ops files from instance metadata (updated by `terraform apply`) ---
for i in 1 2 3 4 5; do
  md oa-config      > "$OPS/config.json.tmp" && break
  echo "metadata not ready, retry $i"; sleep 3
done
mv -f "$OPS/config.json.tmp" "$OPS/config.json"
md oa-ops-py      > "$OPS/oa_ops.py"
md oa-rules-py    > "$OPS/rules.py"
md oa-install-sh  > "$OPS/install-openalgo.sh"
md oa-install-ts-sh > "$OPS/install-trade-sniper.sh"
chmod 750 "$OPS/oa_ops.py" "$OPS/install-openalgo.sh" "$OPS/install-trade-sniper.sh"
chmod 640 "$OPS/rules.py"
chmod 640 "$OPS/config.json"

cfg() { python3 -c "import json,sys;v=json.load(open('$OPS/config.json')).get('$1','');print(str(v).lower() if isinstance(v,bool) else v)"; }

TZ_NAME=$(cfg timezone)
SUMMARY_TIME=$(cfg trade_summary_time)
AUTO_INSTALL=$(cfg auto_install_openalgo)
AUTO_INSTALL_TS=$(cfg auto_install_trade_sniper)
TS_REPO=$(cfg trade_sniper_repo)
SWAP_GB=$(cfg swap_size_gb)

# --- first boot: OS prep ------------------------------------------------------
if [[ ! -f /var/lib/openalgo-bootstrap.done ]]; then
  echo "first boot: preparing OS"
  timedatectl set-timezone "$TZ_NAME" || true
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y --no-install-recommends \
    git curl ca-certificates python3 python3-venv jq unattended-upgrades tzdata sqlite3 openssh-client
  dpkg-reconfigure -f noninteractive unattended-upgrades || true

  if [[ ! -f /swapfile && "${SWAP_GB:-0}" -gt 0 ]]; then
    fallocate -l "${SWAP_GB}G" /swapfile && chmod 600 /swapfile \
      && mkswap /swapfile && swapon /swapfile \
      && echo '/swapfile none swap sw 0 0' >> /etc/fstab
  fi
  touch /var/lib/openalgo-bootstrap.done
  echo "first boot: OS prep done"
fi

# --- NSE holiday: notify + power off (only inside the morning window) ---------
# (skipped for a Telegram "/start force" maintenance start - see oa_ops.py)
if python3 "$OPS/oa_ops.py" holiday-check; then
  echo "NSE holiday - shutting down"
  shutdown -h +1 "NSE holiday"
  exit 0
fi

# --- trade-summary timer (rewritten every boot so tfvars changes apply) -------
cat > /etc/systemd/system/openalgo-summary.service <<EOF
[Unit]
Description=OpenAlgo daily trade summary to Telegram
After=network-online.target openalgo.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $OPS/oa_ops.py summary
EOF

cat > /etc/systemd/system/openalgo-summary.timer <<EOF
[Unit]
Description=OpenAlgo daily trade summary

[Timer]
OnCalendar=Mon..Fri *-*-* ${SUMMARY_TIME}:00 ${TZ_NAME}
Persistent=false
AccuracySec=1s

[Install]
WantedBy=timers.target
EOF
# --- Kite login reminder timer (login_check_times) ---------------------------
LOGIN_TIMES=$(python3 -c "import json;print(' '.join(json.load(open('$OPS/config.json')).get('login_check_times') or []))")

cat > /etc/systemd/system/openalgo-login-check.service <<EOF
[Unit]
Description=OpenAlgo Kite login reminder to Telegram
After=network-online.target openalgo.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $OPS/oa_ops.py login-check
EOF

{
  echo "[Unit]"
  echo "Description=OpenAlgo Kite login reminder"
  echo
  echo "[Timer]"
  for t in $LOGIN_TIMES; do
    echo "OnCalendar=Mon..Fri *-*-* ${t}:00 ${TZ_NAME}"
  done
  echo "Persistent=false"
  echo "AccuracySec=1s"
  echo
  echo "[Install]"
  echo "WantedBy=timers.target"
} > /etc/systemd/system/openalgo-login-check.timer

systemctl daemon-reload
systemctl enable --now openalgo-summary.timer
if [[ -n "$LOGIN_TIMES" ]]; then
  systemctl enable --now openalgo-login-check.timer
  systemctl restart openalgo-login-check.timer
else
  systemctl disable --now openalgo-login-check.timer 2>/dev/null || true
fi
systemctl restart openalgo-summary.timer

# --- Telegram agent: /stop + buttons (Pub/Sub), /autostop, maintenance auto-stop
cat > /etc/systemd/system/openalgo-agent.service <<EOF
[Unit]
Description=OpenAlgo Telegram agent (stop requests, auto-stop)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 $OPS/oa_ops.py agent
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
systemctl daemon-reload
systemctl enable openalgo-agent.service
systemctl restart openalgo-agent.service

# --- optional auto-install ----------------------------------------------------
if [[ "$AUTO_INSTALL" == "true" && ! -f /var/lib/openalgo-installed.done ]]; then
  echo "auto-installing OpenAlgo"
  bash "$OPS/install-openalgo.sh" || echo "auto-install FAILED - see log, run it manually"
fi

# --- trade_sniper (nse_data + agent_trader placeholder) -----------------------
if [[ -f /var/lib/trade-sniper-installed.done ]]; then
  # holidays may have changed in tfvars; Telegram token lives on tmpfs (/run)
  python3 - "$OPS/config.json" /etc/trade-sniper/holidays.csv <<'PY' || echo "holidays.csv refresh failed"
import json, sys
rows = sorted(set(json.load(open(sys.argv[1])).get("nse_holidays") or []))
with open(sys.argv[2], "w", encoding="utf-8") as fh:
    fh.write("date,description\n" + "".join(f"{d},NSE holiday (terraform nse_holidays)\n" for d in rows))
PY
  python3 "$OPS/oa_ops.py" nse-data-env || echo "nse_data.env not written (Telegram alerts off)"
elif [[ "$AUTO_INSTALL_TS" == "true" && -n "$TS_REPO" ]]; then
  echo "auto-installing trade_sniper"
  bash "$OPS/install-trade-sniper.sh" || echo "trade_sniper auto-install FAILED - see log, run it manually"
fi

# --- wait for OpenAlgo (max ~3 min), then say hello ---------------------------
if systemctl list-unit-files openalgo.service >/dev/null 2>&1 && [[ -f /var/lib/openalgo-installed.done ]]; then
  for i in $(seq 1 36); do
    curl -fs -o /dev/null --max-time 3 http://127.0.0.1:5000/ && break
    sleep 5
  done
fi
python3 "$OPS/oa_ops.py" up || echo "telegram 'up' message failed"
echo "===== startup finished $(date -Is) ====="
