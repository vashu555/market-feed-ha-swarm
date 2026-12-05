#!/bin/bash
# Put the host stats agent (monitoring/hostagent.py) on the Hyderabad and micro VMs, so the online monitor
# can show their CPU, memory and disk. Run from the repo root in Git Bash:  bash monitoring/deploy-agents.sh
# On each VM: one plain container "hamon-agent" (python:3.12-alpine, the script mounted read-only),
# published on the VM's NetBird address only (port 19100), read-only, no capabilities, 40 MB memory cap.
# It changes nothing else: no Docker restart, no other container, no firewall change.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . scripts/.env; set +a
SSH=${SSH_BIN:-/c/Windows/System32/OpenSSH/ssh.exe}
IMAGE=python:3.12-alpine

for VM in ${@:-HYDERABAD MICRO}; do   # or name one: bash monitoring/deploy-agents.sh MICRO
  k=${VM}_KEY; h=${VM}_HOST
  echo "== $VM"
  MSYS_NO_PATHCONV=1 "$SSH" -i "${!k}" -o BatchMode=yes -o ConnectTimeout=15 "${!h}" \
    "mkdir -p ~/ha-monitor && cat > ~/ha-monitor/hostagent.py.new && mv ~/ha-monitor/hostagent.py.new ~/ha-monitor/hostagent.py" \
    < monitoring/hostagent.py
  MSYS_NO_PATHCONV=1 "$SSH" -i "${!k}" -o BatchMode=yes -o ConnectTimeout=15 "${!h}" "bash -s -- $IMAGE" <<'EOF'
set -euo pipefail
IMAGE=$1
NB=$(ip -4 -o addr show wt0 | awk '{split($4, a, "/"); print a[1]}')
[ -n "$NB" ] || { echo "no NetBird address"; exit 1; }
sudo docker image inspect "$IMAGE" >/dev/null 2>&1 || sudo docker pull -q "$IMAGE" >/dev/null
sudo docker rm -f hamon-agent >/dev/null 2>&1 || true
sudo docker run -d --name hamon-agent --restart unless-stopped \
  --read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 32 --memory 40m --cpus 0.1 \
  --user 65534 --log-opt max-size=1m --log-opt max-file=1 \
  -p "$NB:19100:9100" -v "$HOME/ha-monitor/hostagent.py:/agent.py:ro" \
  -e PYTHONDONTWRITEBYTECODE=1 "$IMAGE" python /agent.py >/dev/null
sleep 5
echo "agent: $(sudo docker ps --filter name=hamon-agent --format '{{.Status}}') on $NB:19100"
curl -s -m 3 "http://$NB:19100/" | head -c 120; echo
EOF
done
