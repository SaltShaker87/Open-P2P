# Install and run OpenShell + OpenClaw (no sudo)

Written for the DGX Spark (arm64, Docker). For an ordinary x86_64 Linux machine with Podman, see the next section for what differs.

Pinned versions (installed Dec 16, 2026, aarch64 Ubuntu 24.04, Docker 29.6.2, kernel 7.0.0-1019-nvidia with Landlock):

| Piece | Version | Where |
| --- | --- | --- |
| openshell CLI | 0.1.13 (static musl tarball) | ~/openshell-p2p/bin/openshell, symlinked in ~/.local/bin |
| openshell-gateway | 0.1.13 (gnu tarball) | ~/openshell-p2p/bin/openshell-gateway |
| openshell-driver-docker | **0.1.12** (the v0.1.13 release has no docker driver asset) | ~/openshell-p2p/libexec/ (the gateway finds it by relative path) |
| OpenShell runtime images | quay.io/ai-openshell/supervisor:0.1.12, sandbox:0.1.12 (pulled automatically by the driver) | local Docker |
| openclaw | 2026.12.13 | ~/openclaw-p2p (npm prefix; profile `p2p`, state in ~/.openclaw-p2p) |
| @openclaw/openshell-sandbox | 2026.12.13 | ~/.openclaw-p2p/extensions/openshell |
| Node for OpenClaw | 24.24.0 (private copy; nvm's 24.21.0 is below OpenClaw's security floor) | ~/openclaw-p2p/node |

Release assets come from https://github.com/ai-openshell/openshell/releases (NVIDIA/OpenShell redirects there). Verify each tarball against its `*-checksums-sha256.txt`.

## Install (all as the normal user, no sudo)

```bash
B=https://github.com/ai-openshell/openshell/releases/download
mkdir -p ~/openshell-p2p/{dl,bin,libexec,state,logs} && cd ~/openshell-p2p/dl
for f in openshell-aarch64-unknown-linux-musl openshell-gateway-aarch64-unknown-linux-gnu; do curl -fsSLO $B/v0.1.13/$f.tar.gz; tar xzf $f.tar.gz -C ../bin; done
curl -fsSLO $B/v0.1.12/openshell-driver-docker-aarch64-unknown-linux-gnu.tar.gz && tar xzf openshell-driver-docker-*.tar.gz -C ../libexec
ln -sf ~/openshell-p2p/bin/openshell ~/.local/bin/openshell
# mTLS PKI + sandbox JWT keys for the gateway
~/openshell-p2p/bin/openshell-gateway generate-certs --output-dir ~/openshell-p2p/state/tls --server-san 127.0.0.1 --server-san localhost --server-san host.openshell.internal
mkdir -p ~/.config/openshell/gateways/p2p/mtls && cp ~/openshell-p2p/state/tls/ca.crt ~/openshell-p2p/state/tls/client/tls.{crt,key} ~/.config/openshell/gateways/p2p/mtls/
cp openshell/gateway.toml ~/openshell-p2p/gateway.toml && cp openshell/start-gateway.sh ~/openshell-p2p/
tmux new-session -d -s open-p2p-gw ~/openshell-p2p/start-gateway.sh      # gateway on 127.0.0.1:17670
openshell gateway add https://127.0.0.1:17670 --local --name p2p && openshell status

# OpenClaw (private Node, private npm prefix)
cd ~/openclaw-p2p   # download node-v24.x-linux-arm64 into ./node, then:
PATH=~/openclaw-p2p/node/bin:$PATH npm install -g --prefix ~/openclaw-p2p --allow-scripts=openclaw,esbuild,protobufjs openclaw@2026.12.13
PATH=~/openclaw-p2p/bin:~/openclaw-p2p/node/bin:$PATH openclaw --profile p2p plugins install @openclaw/openshell-sandbox
```

Notes:
- `openshell-gateway config preflight` reports `category=malformed` even for a minimal valid v2 file in 0.1.13; starting the gateway is the real check.
- Do not use the installer script on Linux: v0.1.13 publishes no deb/rpm, so it exits with an error.
- The gateway starts the Docker driver itself (it needs `openshell-driver-docker` under `<gateway dir>/../libexec`).
- Ports: OpenShell gateway 127.0.0.1:17670 (explicit in gateway.toml), OpenClaw gateway 18789, mock model 8411.
- Everything is named open-p2p / p2p: Docker image `open-p2p-sandbox:0.2`, tmux session `open-p2p-gw`, sandbox `p2p`, sandbox label `open-p2p`. AUC's containers are untouched.

## x86_64 with rootless Podman

Tested December 21, 2026 with Podman 6.2. The same steps, with these changes:

- Download the `x86_64` files: `openshell-x86_64-unknown-linux-musl`, `openshell-gateway-x86_64-unknown-linux-gnu`, and from v0.1.12 `openshell-driver-podman-x86_64-unknown-linux-gnu`. Use the `linux-x64` Node.
- Start the user socket: `systemctl --user start podman.socket`
- Use the Podman config: `sed "s/UID/$(id -u)/" openshell/gateway-podman.toml > ~/openshell-p2p/gateway.toml`
- Run the demo with `P2P_ENGINE=podman demo/run-demo.sh`
- Keep the install folder path short. The gateway puts a Unix socket under it, and those paths have a limit of about 100 characters.

## Build, lint, run

```bash
docker build -f openshell/Dockerfile -t open-p2p-sandbox:0.2 .
openshell policy lint openshell/policy.yaml          # "Policy is valid (offline)"
openshell sandbox create --name p2p --from open-p2p-sandbox:0.2 --policy openshell/policy.yaml --no-auto-providers --no-tty --detach -- sleep infinity
openshell sandbox exec -n p2p --no-tty -- advisor-prep agent list-cases --json
openshell logs p2p --since 10m --source sandbox | grep -E 'DENIED|ALLOWED'
openshell rule get p2p ; openshell rule reject p2p --chunk-id <id> --reason "..."   # human gate for Policy Advisor proposals
openshell/stop-all.sh                                # delete p2p and oc-* sandboxes; stop OpenClaw gateway, mock model, OpenShell gateway
```

## First smoke test, by hand, December 16 (see openshell/evidence/smoke-test.txt)

- `advisor-prep agent list-cases` and the full chain (load-case, extract-facts, run-checks, two-midnight-map, draft-brief, talking-points) run inside the sandbox as uid 1000 `sandbox` with `--output-root /sandbox/output`; the injected fixture gives the "Security note ... ignored" line.
- Outbound POST to an unlisted host is denied and logged:
  `NET:OPEN [MED] DENIED /usr/bin/curl(90) -> example.invalid:443 [policy:- engine:opa] [reason:transparent_tcp_policy_denied]`
  `NET:OPEN [MED] DENIED /usr/bin/curl(87) -> example.com:443 [policy:- engine:opa] [reason:transparent_tcp_policy_denied]`
- The allow-list works: `HTTP:GET [INFO] ALLOWED GET https://fhir.epic.com/ [policy:epic_fhir_sandbox_readonly engine:l7]` and `HTTP:POST [MED] DENIED POST https://fhir.epic.com/x [policy:- engine:l7]` (python3.12 only).
- Filesystem: `ls /sandbox`, `ls /home`, `ls /root`, `cat /proc/1/environ` return Permission denied (Landlock); writes to /sandbox/input, /usr, /opt/advisor-prep fail; writes to /sandbox/output and /tmp work. Landlock denials do **not** appear as OCSF lines in `openshell logs`; show the EACCES in tool output instead. The sandbox's HOME is /sandbox, which Landlock hides entirely, and the host's ~/.ssh is not in the container.
- Policy Advisor drafted two pending rules after the curl denials (allow curl to example.com / example.invalid). They were rejected with `openshell rule reject`.

## Plan changes from PLAN.md

- Compute driver is **Docker** (Arman approved), not Podman: `openshell/gateway.toml` has `compute_driver = "docker"`, not `podman`.
- The gateway uses mTLS on loopback with its own CA; no sudo was needed anywhere.
- The sandbox image is built locally with Docker (`open-p2p-sandbox:0.2`), so `--from open-p2p-sandbox:0.2` (no `localhost/` prefix).
- Exec into the sandbox: `openshell sandbox exec -n p2p --no-tty -- <cmd>`. Use `bash --noprofile --norc -c` to avoid a harmless "/sandbox/.profile: Permission denied".
- `/sandbox/input` holds a baked copy of fixtures/fhir; there is no upload step.

## The demo

~~~bash
demo/run-demo.sh                 # five charts with the scripted model, no GPU
demo/run-demo.sh --case 04       # one chart
demo/run-demo.sh down            # delete every sandbox and stop the tmux sessions
~~~

It builds the image on every run (quick when nothing changed), starts the OpenShell gateway (17670), the mock model (8411) and the OpenClaw gateway (18789), and applies `openclaw/openclaw.config.json5` to profile `p2p`. It first shows that a plain container can read the other patient's chart. Then each chart gets a fresh OpenClaw session and a fresh sandbox. After each run the host checks the argument again. At the end it prints the worklist, the results and a list of checks, and exits with an error if one failed.

### With a real model

Start llama-server yourself; the demo never does. Large context and disabling hidden thinking tokens matter: OpenClaw's own prompt takes about 10,000 tokens before the chart, and `--reasoning-budget 0` prevents thinking models like Nemotron from burning hundreds of hidden tokens on every tool turn. With `-np 4 -c 131072` (32k per slot, easily within DGX Spark's 128 GB unified RAM), `--jobs 4` runs four charts in parallel:

~~~bash
~/llama.cpp/build/bin/llama-server -m ~/models/NVIDIA-Nemotron-3.5-Lightning-30B-A3B-UD-Q4_K_M.gguf \
  --alias NVIDIA-Nemotron-3.5-Lightning-30B-A3B-UD-Q4_K_M \
  --host 127.0.0.1 --port 8410 --jinja --reasoning-budget 0 -np 4 -c 131072 -ngl 99
curl -s http://127.0.0.1:8410/v1/models        # the id must match openclaw.config.json5, or pass --model <id>

demo/run-demo.sh --real --case 01              # one chart first
demo/run-demo.sh --real --runs 5 --jobs 4      # all five, five times, 4 in parallel
~~~

(If memory is tighter or you prefer one chart at a time, use `-np 1 -c 65536` and omit `--jobs`.)

A run that fails or times out (15 minutes; change it with `P2P_TIMEOUT`, in seconds) is recorded, and the next one starts.

### What is saved

`output/demo/<time>/` is not in git. For each run:

| File | What it shows |
|---|---|
| `tool-calls.txt` | Every command the agent ran and what came back |
| `network-decisions.txt` | What OpenShell allowed and denied |
| `sandbox-output/run-*/drafts/` | Every draft, and why it was refused |
| `sandbox-output/run-*/call-sheet.md` | The page for the physician |
| `host-check/worklist.md` | The second check, outside the sandbox |
| `result.json` | One row of the results table |

`filesystem-probes.txt` and `policy-advisor-proposals.txt` are saved for case-03. `results.md` and `worklist/worklist.md` cover all runs. A scripted run of all five charts is saved in `openshell/evidence/openclaw-e2e/`.

Plan changes found while wiring this up:

- `openclaw agent exec` does not see the OpenShell sandbox backend. Run the OpenClaw gateway (`openclaw gateway run`) and use `openclaw agent`, which goes through it.
- The plugin creates its own sandbox per session (name `oc-*`, scope session), from the image and policy named in the config; the manual `p2p` sandbox is only for hand tests. Each OpenClaw session needs a fresh `--session-id`, because the scripted model picks its next step by counting earlier assistant turns.
- The plugin only accepts a policy file whose directory chain is not group/world-writable (`chmod go-w` on the repo, `openshell/` and the policy file; the demo script does it).
- Under /sandbox only `/sandbox/output` is writable, so the config sets `remoteWorkspaceDir=/sandbox/output/workspace` and `remoteAgentWorkspaceDir=/sandbox/output/agent`. The image removes the /sandbox dotfiles so shells do not print "Permission denied" for .profile.
- Logs and Policy Advisor proposals arrive a few seconds after the command, so the script waits before reading them.
- `openshell-gateway config preflight` says the config is malformed although the gateway runs fine with it; ignore it.

