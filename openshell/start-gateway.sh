#!/usr/bin/env bash
# Starts the Open-P2P OpenShell gateway (docker driver) on 127.0.0.1:17670 in the foreground.
set -euo pipefail
H="${P2P_HOME:-$HOME/openshell-p2p}"
export PATH="$H/bin:$HOME/.local/bin:$PATH"
export OPENSHELL_GATEWAY_CONFIG="$H/gateway.toml"
export OPENSHELL_GATEWAY_CONFIG_DIR=
export OPENSHELL_LOCAL_TLS_DIR="$H/state/tls"
export OPENSHELL_DB_URL="sqlite:$H/state/gateway.db?mode=rwc"
export XDG_DATA_HOME="$H/state/data" XDG_STATE_HOME="$H/state/xdg"
exec "$H/bin/openshell-gateway" 2>&1 | tee -a "$H/logs/gateway.log"
