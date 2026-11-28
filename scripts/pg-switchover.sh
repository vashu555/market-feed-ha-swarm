#!/usr/bin/env bash
# Move the Postgres PRIMARY to the other VM on purpose (planned, no trade lost): e.g. back to
# Hyderabad after a failover, or before maintenance on the primary's VM.
#
#   1. Move the label pg-primary to the other VM. The guard on the old primary's VM then makes its
#      Postgres read-only within ~1 s and disconnects the APIs (the standby is left alone).
#   2. Wait until the standby has received every last change.
#   3. Promote the standby: it is the new primary. Trading pauses for only these few seconds.
#   4. Restart the old primary's service: it copies the new primary's data and runs as standby.
#
# Usage (Git Bash on Windows, or WSL):   scripts/pg-switchover.sh
set -euo pipefail
cd "$(dirname "$0")/.."

# How to run a command on a VM: over SSH (normal), or, for the local test Swarm, docker exec into
# the node containers (DIND_PREFIX=lab- -> lab-mumbai, lab-hyderabad).
if [ -n "${DIND_PREFIX:-}" ]; then
  vm() { local where=$1; shift; docker exec -i "${DIND_PREFIX}$where" sh -c "$*"; }
  D=docker
else
  # shellcheck source=/dev/null
  source scripts/.env
  SSH=${SSH_BIN:-ssh}
  vm() {
    local where=$1; shift
    case $where in
      mumbai)    "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$*" ;;
      hyderabad) "$SSH" -o ConnectTimeout=10 -i "$HYDERABAD_KEY" "$HYDERABAD_HOST" "$*" ;;
    esac
  }
  D="sudo docker"
fi

# Who holds the label now (region of that node), and the target.
labels=$(vm mumbai "$D node ls -q | xargs $D node inspect --format '{{index .Spec.Labels \"region\"}} {{.ID}} {{index .Spec.Labels \"pg-primary\"}}'")
FROM=$(echo "$labels" | awk '$3 == "yes" {print $1}')
case $FROM in
  mumbai) TO=hyderabad ;; hyderabad) TO=mumbai ;;
  *) echo "No VM holds the label pg-primary (or more than one). Fix it first." >&2; exit 1 ;;
esac
FROM_ID=$(echo "$labels" | awk -v r="$FROM" '$1 == r {print $2}')
TO_ID=$(echo "$labels" | awk -v r="$TO" '$1 == r {print $2}')
psql_on() { vm "$1" "$D exec -u postgres \$($D ps -q --filter label=com.docker.swarm.service.name=market_pg_$1) psql -XAtq -d postgres -c \"$2\""; }

[ "$(psql_on "$TO" 'select pg_is_in_recovery()')" = t ] || { echo "pg_$TO is not a running standby; not switching." >&2; exit 1; }
echo "Switching the primary: pg_$FROM -> pg_$TO"

echo "1/4  Label pg-primary -> $TO (the guard on $FROM makes pg_$FROM read-only)"
vm mumbai "$D node update --label-rm pg-primary $FROM_ID >/dev/null && $D node update --label-add pg-primary=yes $TO_ID >/dev/null"
for i in $(seq 1 20); do
  [ "$(psql_on "$FROM" "show default_transaction_read_only")" = on ] && break
  [ "$i" = 20 ] && { echo "pg_$FROM did not become read-only (is the guard running?). Label moved back." >&2
                     vm mumbai "$D node update --label-rm pg-primary $TO_ID >/dev/null && $D node update --label-add pg-primary=yes $FROM_ID >/dev/null"; exit 1; }
  sleep 1
done

LSN=$(psql_on "$FROM" "select pg_current_wal_lsn()")
echo "2/4  Waiting for pg_$TO to receive everything up to $LSN"
until [ "$(psql_on "$TO" "select pg_last_wal_replay_lsn() >= '$LSN'::pg_lsn")" = t ]; do sleep 0.5; done

echo "3/4  Promoting pg_$TO"
[ "$(psql_on "$TO" "select pg_promote(true, 30)")" = t ] || { echo "Promotion failed." >&2; exit 1; }

echo "4/4  Restarting pg_$FROM as the new standby (it copies pg_$TO's data)"
vm mumbai "$D service update --force --detach market_pg_$FROM >/dev/null"
echo "Done. pg_$TO is the primary. Check: scripts/status.sh"
