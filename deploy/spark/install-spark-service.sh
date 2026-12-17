#!/usr/bin/env bash
set -euo pipefail

# One-step installer for always-on DGX Spark hosting (Ubuntu / Linux with systemd).
# After running this once, Advisor Prep starts automatically whenever the Spark turns on,
# and any authorized user on the network can open it with a normal browser bookmark.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
SERVICE_NAME="advisor-prep"
SERVICE_DEST="/etc/systemd/system/${SERVICE_NAME}.service"

echo "Setting up ${SERVICE_NAME} from ${PROJECT_DIR} as user ${RUN_USER}..."

if ! command -v uv >/dev/null 2>&1; then
  echo "Error: 'uv' is not installed yet. Install it first: https://docs.astral.sh/uv/" >&2
  exit 1
fi

(cd "$PROJECT_DIR" && uv sync)

TMP_UNIT="$(mktemp)"
sed \
  -e "s|__USER__|${RUN_USER}|g" \
  -e "s|__WORKDIR__|${PROJECT_DIR}|g" \
  "${SCRIPT_DIR}/advisor-prep.service" > "$TMP_UNIT"

sudo cp "$TMP_UNIT" "$SERVICE_DEST"
rm -f "$TMP_UNIT"

sudo systemctl daemon-reload
sudo systemctl enable --now "${SERVICE_NAME}"

IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
echo ""
echo "Advisor Prep is now running and will start automatically after reboots."
echo "Bookmark URL for users on the network:  http://${IP:-<spark-ip>}:8400"
echo "Check status anytime:                   sudo systemctl status ${SERVICE_NAME}"
