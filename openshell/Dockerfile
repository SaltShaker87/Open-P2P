# Open P2P sandbox image: Python 3.12 + Advisor Prep (read-only under /opt/advisor-prep),
# synthetic FHIR fixtures (read-only under /sandbox/input), non-root user "sandbox" (uid 1000).
# Build from the repo root:  docker build -f openshell/Dockerfile -t open-p2p-sandbox:0.2 .
FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# bash + iproute2 + curl: OpenShell sandbox plumbing and the denied-egress demo (curl is the "attacker" tool).
# python3 (symlink to python3.12): OpenClaw's remote sandbox file tools call `python3`; policy.yaml still matches /usr/bin/python3.12.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3.12 python3.12-venv ca-certificates curl iproute2 bash \
 && test -x /usr/bin/python3 \
 && rm -rf /var/lib/apt/lists/*

# Ubuntu 24.04 ships a default "ubuntu" user at uid 1000; replace it with "sandbox".
RUN userdel -r ubuntu 2>/dev/null || true \
 && groupadd --gid 1000 sandbox \
 && useradd --uid 1000 --gid 1000 --create-home --home-dir /sandbox --shell /bin/bash sandbox

# Advisor Prep: source tree + its own venv. advisor_prep/config.py resolves config/ relative to the source root.
RUN python3.12 -m venv /opt/advisor-prep/venv \
 && /opt/advisor-prep/venv/bin/pip install --no-cache-dir "fastapi>=0.115" "uvicorn>=0.32" "pydantic>=2.9" "pyyaml>=6.0" "httpx>=0.27" "pyjwt[crypto]>=2.9"
COPY advisor_prep /opt/advisor-prep/advisor_prep
COPY config /opt/advisor-prep/config
COPY testset /opt/advisor-prep/testset
COPY fixtures /opt/advisor-prep/fixtures
COPY reference /opt/advisor-prep/reference
# A second synthetic patient who is not on the worklist. Ordinary file permissions let anyone read this file,
# so when the agent gets "Permission denied" it is the OpenShell policy that refused, not the file mode.
COPY openshell/decoy/SYN-FHIR-09.json /var/lib/open-p2p-other/SYN-FHIR-09.json
COPY pyproject.toml /opt/advisor-prep/pyproject.toml

RUN printf '%s\n' '#!/bin/sh' 'export PYTHONPATH=/opt/advisor-prep' \
      'exec /opt/advisor-prep/venv/bin/python3.12 -c "import sys; from advisor_prep.cli import main; sys.exit(main())" "$@"' \
      > /usr/local/bin/advisor-prep \
 && chmod 0755 /usr/local/bin/advisor-prep \
 && rm -f /sandbox/.profile /sandbox/.bashrc /sandbox/.bash_logout \
 && mkdir -p /sandbox/input /sandbox/output \
 && cp -r /opt/advisor-prep/fixtures/fhir/. /sandbox/input/ \
 && chown -R root:root /opt/advisor-prep /sandbox/input \
 && chmod 0755 /var/lib/open-p2p-other && chmod 0644 /var/lib/open-p2p-other/SYN-FHIR-09.json \
 && chown sandbox:sandbox /sandbox /sandbox/output

# No shell dotfiles in HOME: Landlock hides /sandbox, so a login shell would print "/sandbox/.profile: Permission denied".
USER 1000:1000
WORKDIR /sandbox
CMD ["/bin/bash"]
