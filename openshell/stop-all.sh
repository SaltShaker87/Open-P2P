#!/usr/bin/env bash
# Stop and remove the Open P2P sandbox, then stop the OpenShell gateway tmux session. Touches nothing else.
export PATH="$HOME/.local/bin:$PATH"
openshell sandbox delete p2p 2>&1 | tail -1 || true
tmux kill-session -t open-p2p-gw 2>/dev/null && echo "gateway stopped" || echo "gateway was not running"
