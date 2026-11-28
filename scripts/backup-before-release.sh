#!/usr/bin/env bash
# Backup before a release, so it can be undone with scripts/rollback.sh.
# Saves, on BOTH VMs under ~/market-backups/<stamp>/ and on this PC under backups/<stamp>/:
#   - the deployed stack folder (~/market-ha/swarm: stack.yaml, guard.sh, HAProxy config...)
#   - every market_* service's full settings (docker service inspect) and the running image tags
#   - a dump of the trades database (pg_dump from the current primary)
# Images stay on each VM (the old version's tags are not deleted), so a rollback needs no rebuild.
# Usage: scripts/backup-before-release.sh            (prints the stamp to use with rollback.sh)
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
mumbai()    { "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$@"; }
hyderabad() { "$SSH" -o ConnectTimeout=10 -i "$HYDERABAD_KEY" "$HYDERABAD_HOST" "$@"; }
STAMP=$(date -u +%Y%m%d-%H%M%S)
LOCAL=backups/$STAMP; mkdir -p "$LOCAL"

TAG=$(mumbai "sudo docker service inspect market_api --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}'" | sed 's/.*://; s/@.*//')
echo "Backing up release $TAG as $STAMP"

for vm in mumbai hyderabad; do
  $vm "set -e; d=~/market-backups/$STAMP; mkdir -p \$d; cp -a ~/market-ha/swarm \$d/swarm; echo $TAG > \$d/TAG
       sudo docker service ls --format '{{.Name}}' | grep '^market_' > \$d/services.txt
       for s in \$(cat \$d/services.txt); do sudo docker service inspect \$s > \$d/svc-\$s.json; done
       sudo docker image ls --format '{{.Repository}}:{{.Tag}}' | grep '^market-' > \$d/images.txt"
  echo "  $vm: ~/market-backups/$STAMP (stack folder, service settings, image list)"
done

# trades database from the primary (whichever VM holds it)
for vm in mumbai hyderabad; do
  c=$($vm "sudo docker ps -q -f label=com.docker.swarm.service.name=market_pg_$vm" || true)
  [ -n "$c" ] || continue
  if [ "$($vm "sudo docker exec -u postgres $c psql -XAtq -c 'select pg_is_in_recovery()'")" = f ]; then
    $vm "sudo docker exec -u postgres $c pg_dump -Fc -d trades" > "$LOCAL/trades.pgdump"
    $vm "cat > ~/market-backups/$STAMP/trades.pgdump" < "$LOCAL/trades.pgdump"
    rows=$($vm "sudo docker exec -u postgres $c psql -XAtq -d trades -c 'select count(*) from trades'")
    echo "  trades database: $rows rows, dumped from pg_$vm ($(du -h "$LOCAL/trades.pgdump" | cut -f1)), copy on $vm too"
  fi
done
mumbai "tar -C ~/market-backups -czf - $STAMP" > "$LOCAL/mumbai-backup.tgz"
echo "  PC copy: $LOCAL"
echo
echo "To undo the next release: scripts/rollback.sh $STAMP"
