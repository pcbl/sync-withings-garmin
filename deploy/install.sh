#!/usr/bin/env bash
# Native install (no Docker) as a systemd service. Run ON the target host, from
# the project directory:   ./deploy/install.sh [url]
#
# The optional argument writes PUBLIC_URL into .env. Usually called for you by
# deploy/deploy.sh.
#
# Safe to re-run: it upgrades the code and keeps .env and data/ untouched.
# Suits small or 32-bit boards (e.g. Raspberry Pi 3) and hosts where Docker's
# firewall changes are unwelcome (Wi-Fi access points, routers).
set -euo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SERVICE=withings-garmin-sync
PORT_DEFAULT=8099
UV="$HOME/.local/bin/uv"
cd "$APP_DIR"

echo "==> Installing into $APP_DIR as user $(id -un)"

if ! command -v "$UV" >/dev/null 2>&1; then
  if command -v uv >/dev/null 2>&1; then UV="$(command -v uv)"; else
    echo "==> Installing uv (Python manager)"
    curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null
  fi
fi

echo "==> Creating Python 3.12 environment"
[ -x .venv/bin/python ] || "$UV" venv --quiet --python 3.12 .venv
"$UV" pip install --quiet --python .venv/bin/python --reinstall-package withings-garmin-sync .
.venv/bin/python -c "import curl_cffi, garminconnect, fastapi" && echo "    dependencies OK"

mkdir -p data && chmod 700 data
if [ ! -f .env ]; then
  echo "==> Creating .env with a generated admin password"
  umask 077
  {
    echo "PUBLIC_URL="
    echo "ADMIN_PASSWORD=$(.venv/bin/python -c 'import secrets; print(secrets.token_urlsafe(18))')"
    echo "PORT=$PORT_DEFAULT"
    echo "DATA_DIR=$APP_DIR/data"
  } > .env
fi
chmod 600 .env
if [ -n "${1:-}" ]; then
  if ! [[ "$1" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?$ ]]; then
    echo "!! The URL must look like https://host.example.com or http://192.168.1.10:8099" >&2
    exit 2
  fi
  echo "==> Setting PUBLIC_URL=$1"
  grep -v '^PUBLIC_URL=' .env > .env.new || true
  echo "PUBLIC_URL=$1" >> .env.new
  chmod 600 .env.new && mv .env.new .env
fi
grep -q '^DATA_DIR=' .env || echo "DATA_DIR=$APP_DIR/data" >> .env
grep -q '^PORT=' .env || echo "PORT=$PORT_DEFAULT" >> .env
grep -q '^HOST=' .env || echo "HOST=0.0.0.0" >> .env

echo "==> Installing systemd service (needs sudo)"
sudo tee "/etc/systemd/system/$SERVICE.service" >/dev/null <<UNIT
[Unit]
Description=Withings to Garmin Connect weight sync
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$(id -un)
WorkingDirectory=$APP_DIR
EnvironmentFile=$APP_DIR/.env
ExecStart=$APP_DIR/.venv/bin/wgsync serve
Restart=on-failure
RestartSec=15
NoNewPrivileges=true
# Lets the service hear the scale announce itself on the network (ARP), nothing more.
AmbientCapabilities=CAP_NET_RAW
CapabilityBoundingSet=CAP_NET_RAW
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=$APP_DIR/data
MemoryMax=300M

[Install]
WantedBy=multi-user.target
UNIT
sudo systemctl daemon-reload
sudo systemctl enable "$SERVICE" >/dev/null 2>&1

PORT="$(grep '^PORT=' .env | tail -1 | cut -d= -f2)"
if grep -q '^PUBLIC_URL=http' .env; then
  sudo systemctl restart "$SERVICE"
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 2
    if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then
      echo "==> Running. Local health check OK on port $PORT."
      echo "    Web UI: $(grep '^PUBLIC_URL=' .env | cut -d= -f2-)/"
      echo "    Admin password: grep ADMIN_PASSWORD $APP_DIR/.env"
      exit 0
    fi
  done
  echo "!! Service did not answer. Check: journalctl -u $SERVICE -n 50" >&2
  exit 1
fi

cat <<NEXT
==> Installed, not started yet: PUBLIC_URL is still empty.
    Run again with the address you will open in the browser, for example:
      ./deploy/install.sh http://$(hostname -I 2>/dev/null | awk '{print $1}'):$PORT
    For a local-only install also set WEBHOOKS=false in $APP_DIR/.env first.
NEXT
