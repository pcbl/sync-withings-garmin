#!/usr/bin/env bash
# Deploy from your computer to a host over SSH: copy the code, install or
# upgrade it, and (re)start the service.
#
#   ./deploy/deploy.sh pi@192.168.1.10
#   ./deploy/deploy.sh pi@192.168.1.10 http://192.168.1.10:8099   # also sets PUBLIC_URL
#
# Uses your normal SSH login (key or password prompt). Contains no secrets and
# never copies .env or data/: those stay on the host.
set -euo pipefail

TARGET="${1:-${DEPLOY_TARGET:-}}"
PUBLIC_URL="${2:-}"
REMOTE_DIR="withings-garmin-sync"

if [ -z "$TARGET" ]; then
  echo "Usage: $0 user@host [url]" >&2
  exit 2
fi
if [ -n "$PUBLIC_URL" ] && ! [[ "$PUBLIC_URL" =~ ^https?://[A-Za-z0-9.-]+(:[0-9]+)?/?$ ]]; then
  echo "The URL must look like https://host.example.com or http://192.168.1.10:8099" >&2
  exit 2
fi

cd "$(dirname "${BASH_SOURCE[0]}")/.."
SSH_OPTS=(-o ConnectTimeout=10)

echo "==> Copying code to $TARGET:~/$REMOTE_DIR"
rsync -az --delete -e "ssh ${SSH_OPTS[*]}" \
  --exclude '.git' --exclude '.venv' --exclude '__pycache__' --exclude '.pytest_cache' \
  --exclude '/data' --exclude '/.env' --exclude '/.env.*' --include '/.env.example' \
  ./ "$TARGET:$REMOTE_DIR/"

echo "==> Installing and starting on $TARGET"
# shellcheck disable=SC2029  # PUBLIC_URL is validated above and expanded on purpose
ssh "${SSH_OPTS[@]}" "$TARGET" "cd ~/$REMOTE_DIR && ./deploy/install.sh ${PUBLIC_URL%/}"
