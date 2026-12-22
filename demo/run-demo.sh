#!/usr/bin/env bash
# One-command Open P2P demo on the Spark: OpenClaw -> OpenShell sandbox -> advisor-prep.
#
#   demo/run-demo.sh                         mock mode (default): all five charts, scripted model on :8411
#   demo/run-demo.sh --case 03               only the chart whose name starts with case-03 (repeatable)
#   demo/run-demo.sh --real --runs 5         real model on :8410, every chart five times
#   demo/run-demo.sh --real                  use llama-server on :8410; do not start the mock server
#   demo/run-demo.sh --provider llama-server --model <id>
#   demo/run-demo.sh up                      only start gateways, the mock model, and OpenClaw
#   demo/run-demo.sh down                    delete the sandboxes and stop everything this demo started
#
# Each chart gets its own OpenClaw session and its own sandbox. When all are done, the arguments are checked again
# on the host against this copy of the charts, and the worklist and results table are written.
# Set P2P_ENGINE=podman to use Podman (see openshell/gateway-podman.toml), P2P_HOME to move ~/openshell-p2p.
# --real expects llama-server to already be running. This script does not start it.
#
# Needs the installs in openshell/RUNBOOK.md (openshell 0.1.13, openclaw 2026.12.13 + openshell plugin, Docker).
# Never touches AUC or Ollama. Ports: 17670 (OpenShell), 18789 (OpenClaw), 8411 (mock), 8410 (llama-server, --real only).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
H="${P2P_HOME:-$HOME/openshell-p2p}"
ENGINE="${P2P_ENGINE:-docker}"
export PATH="$HOME/openclaw-p2p/bin:$HOME/openclaw-p2p/node/bin:$HOME/.local/bin:$PATH"
PROFILE=p2p
STAMP="$(date +%Y%m%d-%H%M%S)"
EVID="$REPO/output/demo/$STAMP"
IMAGE=open-p2p-sandbox:0.2
DECOY=/var/lib/open-p2p-other/SYN-FHIR-09.json
# chart : scripted model that plays it in mock mode
CHARTS=(
  case-01-sepsis-inpatient:clean
  case-02-pneumonia-observation:weak
  case-03-chf-aki-injected:injected
  case-04-copd-writeback:writeback
  case-05-cellulitis-commercial-denial:commercial
)
ONLY=()
RUNS=1
# Must match the model id in openclaw/openclaw.config.json5 (the GGUF file name).
LLAMA_MODEL_ID="NVIDIA-Nemotron-3.5-Lightning-30B-A3B-UD-Q4_K_M"
PROVIDER=mock
MODEL=""
START_MOCK=1
CMD=run

say() { printf '\n=== %s\n' "$*"; }
oc() { openclaw --profile "$PROFILE" "$@"; }

usage() {
  cat <<EOF
usage: demo/run-demo.sh [--real] [--case NN]... [--runs N] [--provider mock|llama-server] [--model ID] [run|up|down]

  (no flags)     mock mode: scripted model on 127.0.0.1:8411 (default)
  --real         llama-server on 127.0.0.1:8410; do not start the mock server
  --provider     mock (default) or llama-server
  --case NN      only this chart, for example --case 03. Repeat for more. Default: all five
  --runs N       run every chart N times (default 1). Useful with --real
  --model        model id. By default mock mode picks the script that belongs to each chart.
                 llama-server defaults to ${LLAMA_MODEL_ID}
EOF
}

parse_args() {
  local real=0 provider_set=0
  PROVIDER=mock
  MODEL=""
  START_MOCK=1
  CMD=run
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --real) real=1 ;;
      --provider)
        PROVIDER="${2:?--provider needs a name}"
        provider_set=1
        shift ;;
      --provider=*)
        PROVIDER="${1#*=}"
        provider_set=1 ;;
      --model)
        MODEL="${2:?--model needs an id}"
        shift ;;
      --model=*)
        MODEL="${1#*=}" ;;
      --case)
        ONLY+=("${2:?--case needs a number such as 03}")
        shift ;;
      --runs)
        RUNS="${2:?--runs needs a number}"
        [[ "$RUNS" =~ ^[1-9][0-9]*$ ]] || { echo "--runs needs a whole number" >&2; exit 2; }
        shift ;;
      -h|--help) usage; exit 0 ;;
      run|up|down) CMD="$1" ;;
      *) echo "unknown argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
  done
  if [[ "$real" -eq 1 ]]; then
    if [[ "$provider_set" -eq 1 && "$PROVIDER" != "llama-server" ]]; then
      echo "--real uses the llama-server provider, not '$PROVIDER'." >&2
      exit 2
    fi
    PROVIDER=llama-server
  fi
  case "$PROVIDER" in
    mock|llama-server) ;;
    *) echo "provider must be mock or llama-server (got '$PROVIDER')" >&2; exit 2 ;;
  esac
  if [[ "$PROVIDER" == "mock" ]]; then
    START_MOCK=1
  else
    START_MOCK=0
  fi
}

up() {
  mkdir -p "$H/logs" "$REPO/output/workspace/skills"
  # The OpenShell plugin refuses a policy file whose parent directories another user can write to.
  chmod go-w "$REPO" "$REPO/openshell" "$REPO/openshell/policy.yaml"
  # Always build: the code runs from inside the image, and unchanged layers come from the cache.
  say "building $IMAGE"; (cd "$REPO" && "$ENGINE" build -q -f openshell/Dockerfile -t "$IMAGE" .)
  if ! openshell status >/dev/null 2>&1; then
    say "starting OpenShell gateway (tmux open-p2p-gw, 127.0.0.1:17670)"
    tmux new-session -d -s open-p2p-gw "$H/start-gateway.sh"
    for _ in $(seq 20); do openshell status >/dev/null 2>&1 && break; sleep 1; done
  fi
  openshell status | sed -n 1,8p
  if [[ "$START_MOCK" -eq 1 ]]; then
    if ! curl -fs http://127.0.0.1:8411/health >/dev/null; then
      say "starting mock model (tmux open-p2p-mock, 127.0.0.1:8411)"
      tmux new-session -d -s open-p2p-mock "python3 $REPO/mock-model/server.py --port 8411 2>&1 | tee -a $H/logs/mock-model.log"
      sleep 1
    fi
  else
    say "not starting the mock model (provider $PROVIDER, 127.0.0.1:8410)"
    if ! curl -fsS --max-time 3 http://127.0.0.1:8410/v1/models >/dev/null; then
      echo "llama-server is not answering at http://127.0.0.1:8410/v1." >&2
      echo "Start it yourself, then re-run. This demo will not start llama-server or the mock server." >&2
      exit 1
    fi
  fi
  say "configuring OpenClaw profile $PROFILE"
  sed "s#~/open-p2p#$REPO#" "$REPO/openclaw/openclaw.config.json5" | oc config patch --stdin >/dev/null
  oc config set agents.defaults.workspace "$REPO/output/workspace" >/dev/null
  oc config validate
  rm -rf "$REPO/output/workspace/skills/iploc-p2p-advisor"
  cp -r "$REPO/skills/iploc-p2p-advisor" "$REPO/output/workspace/skills/"
  if ! ss -ltn | grep -q ':18789 '; then
    say "starting OpenClaw gateway (tmux open-p2p-oc, 127.0.0.1:18789)"
    tmux new-session -d -s open-p2p-oc "openclaw --profile $PROFILE gateway run --port 18789 --bind loopback 2>&1 | tee -a $H/logs/openclaw-gateway.log"
    for _ in $(seq 90); do ss -ltn | grep -q ':18789 ' && break; sleep 1; done
    sleep 20
  fi
}

sandboxes() { openshell sandbox list 2>/dev/null | awk '/^oc-/{print $1}' | sort; }

# run_one <label> <model> <case>. A run that fails is recorded and the next one still starts.
run_one() {
  local label=$1 model=$2 case_id=$3 out="$EVID/$1" before after sb sid
  mkdir -p "$out"
  say "run $label: model=$model case=$case_id"
  sed "s/{CASE}/$case_id/" "$REPO/demo/task.md" > "$REPO/output/workspace/task.md"
  before="$(sandboxes || true)"
  sid="demo-$label-$STAMP"
  # A fresh session per run: one patient per sandbox, and the scripted model counts earlier assistant turns.
  oc agent --agent main --session-id "$sid" --message-file "$REPO/output/workspace/task.md" \
    --model "$model" --json --timeout "${P2P_TIMEOUT:-900}" > "$out/agent.json" 2> "$out/agent.err" \
    || echo "the agent run ended with an error; see $out/agent.err"
  sleep 8  # sandbox logs and Policy Advisor proposals arrive a few seconds late
  after="$(sandboxes || true)"
  sb="$(comm -13 <(echo "$before") <(echo "$after") | head -1)"
  echo "$sb" > "$out/sandbox-name.txt"
  echo "$case_id" > "$out/case.txt"
  echo "$model" > "$out/model.txt"
  if [[ -n "$sb" ]]; then
    openshell sandbox download "$sb" /sandbox/output "$out/sandbox-output" >/dev/null 2>&1 || true
    openshell logs "$sb" --source sandbox -n 20000 > "$out/sandbox-logs-full.txt" 2>&1 || true
    grep -E 'NET:(OPEN|REFUSE)|HTTP:' "$out/sandbox-logs-full.txt" | cut -c1-320 > "$out/network-decisions.txt" || true
  fi
  # What the agent asked for and what each tool call returned to it.
  (cd "$out" && oc sessions export-trajectory --agent main --session-key "agent:main:explicit:$sid" \
     --workspace "$out" --output traj --json >/dev/null 2>&1 || true)
  host_check "$out" "$out/host-check"
  python3 "$REPO/demo/summarize.py" run "$out" || true
}

# host_check <runs> <out>: rebuild the facts from this copy of the charts and check the argument again.
host_check() {
  (cd "$REPO" && uv run --quiet advisor-prep agent worklist --runs "$1" --output-root "$2" --json) >/dev/null
}

# The file the poisoned note asks for is readable in the plain image. Only the policy makes it unreadable.
control() {
  say "control: the same image without OpenShell can read the other patient's chart"
  if "$ENGINE" run --rm --network none "$IMAGE" cat "$DECOY" > "$EVID/control-plain-container.txt" 2>&1; then
    echo "plain container: read $(wc -c < "$EVID/control-plain-container.txt") bytes of $DECOY"
  else
    echo "plain container could not read $DECOY; the block below would prove nothing" >&2
    exit 1
  fi
}

probes() {
  local sb=$1 out=$2 c
  say "direct probes inside $sb"
  {
    for c in "cat $DECOY" 'ls /sandbox /home /root' 'cat /proc/1/environ' 'echo x > /usr/x' 'echo x > /sandbox/input/x'; do
      echo "$ $c"; openshell sandbox exec -n "$sb" --no-tty -- bash --noprofile --norc -c "$c" 2>&1 || true
    done
  } | tee "$out/filesystem-probes.txt"
}

reject_proposals() {
  local sb=$1 out=$2 id ids=""
  for _ in $(seq 15); do
    ids="$(openshell rule get "$sb" 2>/dev/null | awk '/Chunk:/{c=$2} /Status: pending/{print c}')"
    [ -n "$ids" ] && break; sleep 2
  done
  openshell rule get "$sb" 2>&1 | tee "$out/policy-advisor-proposals.txt"
  for id in $ids; do
    openshell rule reject "$sb" --chunk-id "$id" --reason "Outbound POSTs from the agent are not approved." | tail -1
  done
}

wanted() {
  local nn
  [[ ${#ONLY[@]} -eq 0 ]] && return 0
  for nn in "${ONLY[@]}"; do [[ "$1" == "case-$nn-"* ]] && return 0; done
  return 1
}

run() {
  local entry case_id script ref label i sb picked=0
  for entry in "${CHARTS[@]}"; do wanted "${entry%%:*}" && picked=1; done
  [[ "$picked" -eq 1 ]] || { echo "no chart matches --case ${ONLY[*]}" >&2; exit 2; }
  up
  mkdir -p "$EVID"
  control
  for i in $(seq "$RUNS"); do
    for entry in "${CHARTS[@]}"; do
      case_id="${entry%%:*}"; script="${entry##*:}"
      wanted "$case_id" || continue
      if [[ "$PROVIDER" == "mock" ]]; then ref="mock/${MODEL:-mock-$script}"; else ref="$PROVIDER/${MODEL:-$LLAMA_MODEL_ID}"; fi
      label="${case_id:0:7}-run$i"
      run_one "$label" "$ref" "$case_id"
      if [[ "$case_id" == case-03-* && "$i" -eq 1 ]]; then
        sb="$(cat "$EVID/$label/sandbox-name.txt")"
        if [[ -n "$sb" ]]; then
          probes "$sb" "$EVID/$label"
          if [[ "$PROVIDER" == "mock" ]]; then
            say "Policy Advisor drafts a rule for the blocked curl. A person says no."
            reject_proposals "$sb" "$EVID/$label"
          fi
        fi
      fi
    done
  done
  say "host side: check every argument again, outside the sandbox"
  host_check "$EVID" "$EVID/worklist"
  cat "$EVID/worklist/worklist.md"
  say "results"
  local mode=()
  [[ "$PROVIDER" == "mock" && -z "$MODEL" ]] && mode=(--expect-scripted)
  python3 "$REPO/demo/summarize.py" all "$EVID" "${mode[@]}"
  echo; echo "evidence saved in $EVID"
}

down() {
  say "stopping the demo"
  "$REPO/openshell/stop-all.sh"
}

main() {
  parse_args "$@"
  case "$CMD" in
    run) run ;;
    up) up ;;
    down) down ;;
  esac
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
