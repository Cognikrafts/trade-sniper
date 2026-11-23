#!/usr/bin/env bash
# =============================================================================
# Install OpenAlgo for SSH-tunnel access (no domain, no nginx, no open ports).
#
#   sudo /opt/openalgo-ops/install-openalgo.sh
#
# * dedicated system user "openalgo", code in /opt/openalgo
# * .env from .sample.env, broker fields EMPTY (add keys in the web UI),
#   Flask + WebSocket bound to 127.0.0.1 only
# * systemd unit openalgo.service running gunicorn (1 eventlet worker) on
#   127.0.0.1:5000 - the same server OpenAlgo's own installer uses.
#   NOT `uv run app.py`: that starts Werkzeug's dev server, which
#   Flask-SocketIO refuses to run without a TTY (i.e. under systemd):
#   "RuntimeError: The Werkzeug web server is not designed to run in production"
#
# Safe to re-run: an existing /opt/openalgo/.env is NEVER overwritten
# (it holds APP_KEY / API_KEY_PEPPER / FERNET_SALT - losing them makes stored
# passwords and broker tokens unreadable).
# =============================================================================
set -euo pipefail

[[ $EUID -eq 0 ]] || { echo "run with sudo"; exit 1; }

OPS=/opt/openalgo-ops
APP=/opt/openalgo
USER_NAME=openalgo
cfg() { python3 -c "import json;print(json.load(open('$OPS/config.json')).get('$1',''))"; }

REPO=$(cfg openalgo_repo)
REF=$(cfg openalgo_ref)
BROKERS=$(cfg openalgo_valid_brokers)

echo ">> python version: $(python3 --version)"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3,12) else 1)' \
  || { echo "OpenAlgo needs Python >= 3.12"; exit 1; }

# --- user ---------------------------------------------------------------------
if ! id "$USER_NAME" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir /home/$USER_NAME --shell /usr/sbin/nologin "$USER_NAME"
fi

# --- uv (Astral standalone installer, per-user) -------------------------------
if [[ ! -x /home/$USER_NAME/.local/bin/uv ]]; then
  echo ">> installing uv"
  sudo -u "$USER_NAME" -H bash -c 'curl -LsSf https://astral.sh/uv/install.sh | sh'
fi
UV=/home/$USER_NAME/.local/bin/uv

# --- code -----------------------------------------------------------------------
if [[ ! -d $APP/.git ]]; then
  echo ">> cloning $REPO ($REF)"
  install -d -o "$USER_NAME" -g "$USER_NAME" "$APP"
  sudo -u "$USER_NAME" -H git clone --filter=blob:none --branch "$REF" "$REPO" "$APP"
else
  echo ">> repo exists, leaving code as is (use OpenAlgo's update procedure to upgrade)"
fi

# --- .env (only if missing) -----------------------------------------------------
if [[ ! -f $APP/.env ]]; then
  echo ">> creating .env"
  sudo -u "$USER_NAME" cp "$APP/.sample.env" "$APP/.env"
  BROKERS="$BROKERS" python3 - "$APP/.env" <<'PY'
import os, re, sys
path = sys.argv[1]
s = open(path, encoding="utf-8").read()
def setv(key, val):
    global s
    pat = re.compile(r"^(\s*" + re.escape(key) + r"\s*=\s*).*$", re.M)
    if pat.search(s):
        s = pat.sub(lambda m: f"{m.group(1)}'{val}'", s, count=1)
    else:
        s += f"\n{key} = '{val}'\n"
# broker keys are entered in the web UI (encrypted in the DB)
for k in ("BROKER_API_KEY", "BROKER_API_SECRET", "BROKER_API_KEY_MARKET",
          "BROKER_API_SECRET_MARKET", "REDIRECT_URL"):
    setv(k, "")
setv("VALID_BROKERS", os.environ["BROKERS"])
# loopback only - reached through the SSH tunnel
setv("HOST_SERVER", "http://127.0.0.1:5000")
setv("FLASK_HOST_IP", "127.0.0.1")
setv("FLASK_PORT", "5000")
setv("FLASK_DEBUG", "False")
setv("WEBSOCKET_HOST", "127.0.0.1")
setv("WEBSOCKET_URL", "ws://127.0.0.1:8765")
setv("ZMQ_HOST", "127.0.0.1")
setv("NGROK_ALLOW", "FALSE")
setv("TRUST_PROXY_HEADERS", "FALSE")
setv("MCP_HTTP_ENABLED", "False")
setv("LOG_TO_FILE", "True")
open(path, "w", encoding="utf-8").write(s)
PY
fi
chown "$USER_NAME:$USER_NAME" "$APP/.env"
chmod 600 "$APP/.env"

# --- dependencies ----------------------------------------------------------------
echo ">> installing Python dependencies (first time takes a few minutes)"
sudo -u "$USER_NAME" -H bash -c "cd $APP && $UV sync"

# Production WSGI server (gunicorn + eventlet) into the same venv. Only these two
# packages, at the versions OpenAlgo pins in requirements-nginx.txt, so the rest
# of the venv stays exactly as `uv sync` resolved it from the lockfile.
echo ">> installing gunicorn + eventlet"
mapfile -t PROD_REQS < <(grep -E '^(gunicorn|eventlet)[[:space:]]*([<>=!~].*)?$' \
  "$APP/requirements-nginx.txt" 2>/dev/null | sed 's/[[:space:]]*#.*//' || true)
if [[ ${#PROD_REQS[@]} -lt 2 ]]; then
  PROD_REQS=("gunicorn>=25.0,<26" "eventlet==0.41.2")
fi
echo "   ${PROD_REQS[*]}"
sudo -u "$USER_NAME" -H "$UV" pip install --python "$APP/.venv/bin/python" "${PROD_REQS[@]}"
[[ -x $APP/.venv/bin/gunicorn ]] || { echo "gunicorn not installed in $APP/.venv"; exit 1; }

# --- systemd --------------------------------------------------------------------
# -w 1 is required: Socket.IO + OpenAlgo's WebSocket/ZMQ threads need ONE process.
# Bound to loopback only - reached through the SSH tunnel.
cat > /etc/systemd/system/openalgo.service <<EOF
[Unit]
Description=OpenAlgo
After=network-online.target
Wants=network-online.target

[Service]
User=$USER_NAME
Group=$USER_NAME
WorkingDirectory=$APP
Environment=PYTHONUNBUFFERED=1
# thread limits (as in OpenAlgo's installer) - avoids RLIMIT_NPROC issues
Environment=OPENBLAS_NUM_THREADS=2 OMP_NUM_THREADS=2 MKL_NUM_THREADS=2
Environment=NUMEXPR_NUM_THREADS=2 NUMBA_NUM_THREADS=2
ExecStart=$APP/.venv/bin/gunicorn --worker-class eventlet -w 1 --bind 127.0.0.1:5000 --timeout 300 --log-level info app:app
Restart=on-failure
RestartSec=10
TimeoutStopSec=45
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
EOF

# drop any manual override (e.g. a hand-made fix) so this unit is what runs
rm -rf /etc/systemd/system/openalgo.service.d
systemctl daemon-reload
systemctl reset-failed openalgo.service 2>/dev/null || true
systemctl enable openalgo.service
systemctl restart openalgo.service
touch /var/lib/openalgo-installed.done

echo ">> waiting for OpenAlgo on 127.0.0.1:5000"
for i in $(seq 1 60); do
  if curl -fs -o /dev/null --max-time 3 http://127.0.0.1:5000/; then
    echo ">> OpenAlgo is up."
    break
  fi
  sleep 5
done
systemctl --no-pager status openalgo.service | head -n 15 || true

cat <<'TXT'

Next:
  1. On your PC:  terraform output tunnel_command   -> run it, keep it open
  2. Browse http://127.0.0.1:5000 -> create admin account -> enable TOTP
  3. Broker Configuration -> Zerodha -> API key/secret -> Login with Zerodha
  4. API Key page -> generate -> store in Secret Manager (see terraform output secret_commands)
  5. Test notifications:  sudo /opt/openalgo-ops/oa_ops.py test
Logs: sudo journalctl -fu openalgo
TXT
