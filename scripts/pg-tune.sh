#!/usr/bin/env bash
# Postgres settings applied to the RUNNING servers (no restart: reload only). Safe to re-run.
#
# wal_retrieve_retry_interval = 200ms (default 5s)
#   After the primary disappears, a standby waits this long between attempts to get more WAL, and it
#   only acts on a promote request between attempts. With the default, a promotion took anywhere
#   from 0.5 s to 5.4 s (measured 2026-11-28: "received promote request" at 14.859, done at 19.861).
#   With 200 ms it is consistently under a second. Kept in postgresql.auto.conf, which a re-copied
#   standby takes over from the primary (pg_basebackup), so it survives failovers.
# Usage: scripts/pg-tune.sh            (DIND_PREFIX=lab- for the local lab)
set -euo pipefail
cd "$(dirname "$0")/.."
SQL="ALTER SYSTEM SET wal_retrieve_retry_interval = '200ms'"
if [ -n "${DIND_PREFIX:-}" ]; then
  run() { docker exec "${DIND_PREFIX}$1" sh -c "$2"; }
else
  # shellcheck source=/dev/null
  source scripts/.env
  SSH=${SSH_BIN:-ssh}
  run() { local k h; k=$(echo "$1" | tr a-z A-Z)_KEY; h=$(echo "$1" | tr a-z A-Z)_HOST; "$SSH" -o ConnectTimeout=10 -i "${!k}" "${!h}" "$2"; }
fi
SUDO=${DIND_PREFIX:+}; SUDO=${SUDO:-$([ -n "${DIND_PREFIX:-}" ] || echo sudo)}
for vm in mumbai hyderabad; do
  out=$(run $vm "c=\$($SUDO docker ps -q -f label=com.docker.swarm.service.name=market_pg_$vm); [ -n \"\$c\" ] || { echo 'not running'; exit 0; }
    $SUDO docker exec -u postgres \$c psql -XAtq -c \"$SQL\" -c 'select pg_reload_conf()' >/dev/null &&
    $SUDO docker exec -u postgres \$c psql -XAtq -c 'show wal_retrieve_retry_interval'")
  echo "pg_$vm: wal_retrieve_retry_interval = $out"
done
