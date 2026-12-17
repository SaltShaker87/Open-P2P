#!/usr/bin/env bash
# Delete the Open P2P sandboxes (p2p and the oc-* ones OpenClaw creates) and stop the tmux sessions this project started:
# open-p2p-oc (OpenClaw gateway), open-p2p-mock (mock model), open-p2p-gw (OpenShell gateway). Touches nothing else.
export PATH="$HOME/openclaw-p2p/bin:$HOME/openclaw-p2p/node/bin:$HOME/.local/bin:$PATH"
tmux kill-session -t open-p2p-oc 2>/dev/null && echo "openclaw gateway stopped" || echo "openclaw gateway was not running"
if openshell status >/dev/null 2>&1; then
  for s in $(openshell sandbox list 2>/dev/null | awk '/^(oc-|p2p )/{print $1}'); do openshell sandbox delete "$s" 2>&1 | tail -1; done
fi
tmux kill-session -t open-p2p-mock 2>/dev/null && echo "mock model stopped" || echo "mock model was not running"
sleep 3
tmux kill-session -t open-p2p-gw 2>/dev/null && echo "openshell gateway stopped" || echo "openshell gateway was not running"
