#!/usr/bin/env bash
# Undo a release: put back the stack saved by scripts/backup-before-release.sh.
# Usage: scripts/rollback.sh <stamp>        (e.g. scripts/rollback.sh 20261128-060000)
#
# 1. waits until the order journals have handed every order to Postgres (nothing is lost)
# 2. re-deploys the saved stack folder with the saved version (its images are still on both VMs)
# 3. once the APIs run the old version again, removes the services the old stack didn't have
# The trades database is NOT touched (same table in every version). Its dump in the backup is only
# for a disaster; how to restore it is printed at the end.
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
STAMP=${1:?usage: scripts/rollback.sh <stamp>   (see ~/market-backups on Mumbai)}
SSH=${SSH_BIN:-ssh}
mumbai()    { "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$@"; }
hyderabad() { "$SSH" -o ConnectTimeout=10 -i "$HYDERABAD_KEY" "$HYDERABAD_HOST" "$@"; }
B="~/market-backups/$STAMP"
mumbai "test -f $B/swarm/stack.yaml" || { echo "No backup $STAMP on Mumbai." >&2; exit 1; }
TAG=$(mumbai "cat $B/TAG")
echo "Rolling back to release $TAG (backup $STAMP)"

echo "1/3  Journals: every order handed to Postgres?"
# "pending" (handed out, not yet confirmed in Postgres) + "lag" (not handed out yet) of the ingest group
WAITING='c=$(sudo docker ps -q -f label=com.docker.swarm.service.name=market_journal_REGION); [ -n "$c" ] || { echo none; exit 0; }
  sudo docker exec $c sh -c '"'"'redis-cli --no-auth-warning -a "$(cat /run/secrets/journal_password)" xinfo groups orders 2>/dev/null'"'"' \
  | awk '"'"'p=="pending"{pd=$0} p=="lag"{lg=$0} {p=$0} END{print pd+lg}'"'"''
for vm in mumbai hyderabad; do
  for _ in $(seq 1 30); do
    left=$($vm "${WAITING//REGION/$vm}" 2>/dev/null || echo none)
    case "$left" in 0|none|"") break ;; esac
    echo "     journal_$vm: $left orders not yet in Postgres, waiting"; sleep 2
  done
  echo "     journal_$vm: ${left:-none} orders waiting"
done

echo "2/3  Re-deploying the saved stack (version $TAG)"
for vm in mumbai hyderabad; do $vm "rm -rf ~/market-ha/swarm && cp -a $B/swarm ~/market-ha/swarm"; done
mumbai "cd ~/market-ha/swarm && sudo MARKET_TAG=$TAG docker stack deploy -c stack.yaml --resolve-image never market"

echo "3/3  Removing services the old stack didn't have (after the APIs are back on $TAG)"
for _ in $(seq 1 60); do
  have=$(mumbai "sudo docker service ps market_api --filter desired-state=running --format '{{.Image}} {{.CurrentState}}' | grep -c 'market-api:$TAG Running'")
  [ "$have" -ge 4 ] && break; sleep 5
done
extra=$(mumbai "sudo docker service ls --format '{{.Name}}' | grep '^market_' | grep -vxF -f $B/services.txt | tr '\n' ' '")
if [ -n "${extra// /}" ]; then mumbai "sudo docker service rm $extra >/dev/null" && echo "     removed: $extra"; fi
sleep 10
mumbai "sudo docker service ls --format '{{.Name}}  {{.Replicas}}  {{.Image}}'"
echo
echo "Done: release $TAG is back. Journal data volumes are kept (journal_*_data); the journal container on"
echo "micro-lb-2 keeps running, unused (stop it with: sudo docker stop market_journal_micro)."
echo "Database dump of $STAMP (only if the database itself were damaged): backups/$STAMP/trades.pgdump"
echo "  restore into the primary: sudo docker exec -i <pg container> pg_restore -U postgres -d trades --clean < trades.pgdump"
