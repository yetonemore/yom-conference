#!/usr/bin/env bash
# Install the Yet One More Conference Room on Ubuntu.
# Runs on a machine you choose.
#
# Deliberately minimal: system python3 + venv only —
# no conda/pyenv/poetry, no browser-automation or heavy native deps. Idempotent
# enough to re-run for upgrades.
#
# Usage (from a checkout of this repo on the VM):
#   sudo bash deploy/install.sh
#
# Env overrides: APP_DIR (default /opt/conference), SERVICE_USER (default conference).

set -euo pipefail

APP_DIR="${APP_DIR:-/opt/conference}"
SERVICE_USER="${SERVICE_USER:-conference}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> System packages (python3-venv, python3-pip)"
apt-get update -y
apt-get install -y python3-venv python3-pip

echo "==> Service user: ${SERVICE_USER}"
id -u "${SERVICE_USER}" >/dev/null 2>&1 || \
  useradd --system --home "${APP_DIR}" --shell /usr/sbin/nologin "${SERVICE_USER}"

echo "==> Sync app -> ${APP_DIR}"
mkdir -p "${APP_DIR}"
# BL-021: --delete removes anything in APP_DIR that is absent from the repo
# checkout, so EVERY path that the running service creates must be excluded or
# a reinstall destroys it. That is not just secrets:
#   logs/       — the stenographer's durable minutes and the OI-4 resource
#                 telemetry, both generated on the VM and not in the checkout
#   config.yaml — the operator's live panel config (gitignored, so never in
#                 the checkout)
#   sessions/   — live SQLite working state
#   .env        — token + provider keys
# Adding a new runtime directory? Add it here too. tests/test_deploy.py guards
# this list.
if command -v rsync >/dev/null 2>&1; then
  rsync -a --delete \
    --exclude '.venv' --exclude '.git' --exclude '.env' \
    --exclude 'sessions' --exclude '__pycache__' \
    --exclude 'logs' --exclude 'config.yaml' \
    "${REPO_DIR}/" "${APP_DIR}/"
else
  # S8: no rsync. Copy the checkout, but never .git, .env, sessions/, or logs/.
  shopt -s dotglob nullglob
  for entry in "${REPO_DIR}"/*; do
    base="$(basename "${entry}")"
    case "${base}" in
      .git|.env|sessions|logs) continue ;;
    esac
    cp -r "${entry}" "${APP_DIR}/"
  done
  shopt -u dotglob nullglob
fi

echo "==> venv + dependencies"
python3 -m venv "${APP_DIR}/.venv"
"${APP_DIR}/.venv/bin/pip" install --upgrade pip
"${APP_DIR}/.venv/bin/pip" install -r "${APP_DIR}/requirements.txt"
"${APP_DIR}/.venv/bin/pip" install -e "${APP_DIR}"

echo "==> .env"
if [ ! -f "${APP_DIR}/.env" ]; then
  cp "${APP_DIR}/.env.example" "${APP_DIR}/.env"
  echo "    Created ${APP_DIR}/.env from example."
  echo "    EDIT IT before starting: set CONFERENCE_AUTH_TOKEN (never leave 'change-me'"
  echo "    on a non-loopback bind) and, for live mode, the provider API keys."
fi

echo "==> Ownership"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${APP_DIR}"

echo "==> systemd unit"
cp "${APP_DIR}/deploy/conference.service" /etc/systemd/system/conference.service
systemctl daemon-reload
systemctl enable conference.service

cat <<EOF

==> Done.
   1. Edit ${APP_DIR}/.env  (token + provider keys)
   2. sudo systemctl start conference.service
   3. HTTPS: put Caddy in front (deploy/Caddyfile) OR set CONFERENCE_TLS_* in .env.
   4. Check:  systemctl status conference.service  &&  journalctl -u conference -f
EOF
