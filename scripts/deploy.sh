#!/usr/bin/env bash
# Apply changes to swarm/stack.yaml or swarm/haproxy-swarm.cfg WITHOUT building new images.
# Keeps the app version that is running now. For code changes use scripts/release.sh instead.
#
# Usage (from Git Bash on Windows, or WSL):   scripts/deploy.sh
# Swarm only touches services whose settings changed; the others keep running untouched.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
mumbai()    { "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$@"; }
hyderabad() { "$SSH" -o ConnectTimeout=10 -i "$HYDERABAD_KEY" "$HYDERABAD_HOST" "$@"; }
# shellcheck source=/dev/null
source scripts/lib-stack.sh

# The version running now, read from the API service (market-api:<tag>).
TAG=$(mumbai "sudo docker service inspect market_api --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}'" | sed 's/.*://; s/@.*//')
[ -n "$TAG" ] || { echo "Could not read the running version from market_api." >&2; exit 1; }
echo "Running version: $TAG (kept)"

HAVE=$(mumbai "sudo docker secret ls --format '{{.Name}}'")
for s in cf_tunnel_token cf_tunnel_token_mumbai cf_tunnel_token_hyderabad journal_password; do
  if grep -q "name: $s\$" swarm/stack.yaml && ! grep -qx "$s" <<<"$HAVE"; then
    case $s in
      journal_password) echo "The Swarm secret $s does not exist yet. Run scripts/journal-micro.sh first." >&2 ;;
      *) echo "The Swarm secret $s does not exist yet. Run scripts/demo/set-tunnel-token.ps1 first (see its header for -Tunnel)." >&2 ;;
    esac
    exit 1
  fi
done

echo "1/2  Copying swarm/ to ~/market-ha on both VMs"
for vm in mumbai hyderabad; do
  tar -czf - swarm | $vm "mkdir -p ~/market-ha && tar -xzf - -C ~/market-ha"
done

JOURNAL_MICRO_ADDR=$(journal_micro_addr) || exit 1

echo "2/2  Deploying the stack"
mumbai "cd ~/market-ha/swarm && sudo MARKET_TAG=$TAG JOURNAL_MICRO_ADDR=$JOURNAL_MICRO_ADDR docker stack deploy -c stack.yaml --resolve-image never market"
retire_old_services
sleep 15
mumbai "sudo docker service ls --format '{{.Name}}  {{.Replicas}}  {{.Image}}'"
echo
echo "Done. Check everything with: scripts/status.sh"
