#!/usr/bin/env bash
# One-time preparation for the two Postgres servers (run BEFORE the first deploy that has them).
# Safe to run again: it only creates what is missing.
#
#   1. Swarm secrets pg_password (the API's database user) and pg_repl_password (the standby's
#      replication user): random, made on the Mumbai VM, never printed or written to a file.
#   2. Node label pg-primary=yes on the Hyderabad VM: the first primary. Afterwards only the guard
#      (failover) and scripts/pg-switchover.sh move it.
#
# Usage (Git Bash on Windows, or WSL):   scripts/pg-setup.sh
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
HYD=${HYDERABAD_NODE:-oci-hyderabad}
mumbai() { "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$@"; }

for s in pg_password pg_repl_password; do
  if mumbai "sudo docker secret ls --format '{{.Name}}' | grep -qx $s"; then
    echo "secret $s: exists (kept)"
  else
    mumbai "openssl rand -hex 24 | tr -d '\n' | sudo docker secret create $s - >/dev/null" && echo "secret $s: created"
  fi
done

holders=$(mumbai "sudo docker node ls -q | xargs sudo docker node inspect --format '{{.Description.Hostname}} {{index .Spec.Labels \"pg-primary\"}}'" | awk '$2 == "yes" {print $1}')
if [ -n "$holders" ]; then
  echo "label pg-primary: already on $holders (kept)"
else
  mumbai "sudo docker node update --label-add pg-primary=yes $HYD >/dev/null" && echo "label pg-primary: set on $HYD"
fi
echo
echo "Region labels (each Postgres is pinned by these):"
mumbai "sudo docker node ls -q | xargs sudo docker node inspect --format '  {{.Description.Hostname}}: region={{index .Spec.Labels \"region\"}} pg-primary={{index .Spec.Labels \"pg-primary\"}}'"
