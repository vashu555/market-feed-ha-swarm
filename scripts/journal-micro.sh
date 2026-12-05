#!/usr/bin/env bash
# The 3rd order journal, on micro-lb-2. Run once before the first deploy with journals (safe to re-run).
#
# Why outside Swarm: micro-lb-2 is a drained manager (it votes, it runs no Swarm task). Un-draining it
# would let every "global" service (HAProxy, tunnel, guard) start there too. So its journal is one
# plain container with a restart policy, listening ONLY on micro-lb-2's NetBird address.
#
# What it does:
#   1. creates the Swarm secret journal_password (random, generated on Mumbai, never shown or kept in
#      a file on this PC) and gives the same password to micro-lb-2 (/etc/market-journal/password, root only)
#   2. starts market_journal_micro (redis, every write fsync'd before the answer, data in a volume)
#   3. checks Mumbai and Hyderabad can reach it
#   The start command removes /tmp/auth.conf before writing it: when this same container restarts, the
#   kernel rule fs.protected_regular stops root from overwriting a /tmp file owned by redis, and the
#   journal would crash-loop (found in the 2026-12-05 container crash test; the running production
#   container keeps the old command until it is recreated at a planned time).
# Usage (Git Bash or WSL):   scripts/journal-micro.sh
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
mumbai()    { "$SSH" -o ConnectTimeout=10 -i "$MUMBAI_KEY" "$MUMBAI_HOST" "$@"; }
hyderabad() { "$SSH" -o ConnectTimeout=10 -i "$HYDERABAD_KEY" "$HYDERABAD_HOST" "$@"; }
micro()     { "$SSH" -o ConnectTimeout=10 -i "$MICRO_KEY" "$MICRO_HOST" "$@" 2> >(grep -v -i 'post-quantum\|store now\|upgraded\|openssh.com/pq' >&2); }
PORT=${JOURNAL_MICRO_PORT:-16379}
IMAGE=redis:7.4-alpine

# micro-lb-2's address inside the Swarm (its NetBird IP): the drained manager.
ADDR=$(mumbai "sudo docker node ls --format '{{.ID}} {{.Availability}}' | awk '\$2==\"Drain\" {print \$1}' | head -1 | xargs -r sudo docker node inspect --format '{{.Status.Addr}}'")
[ -n "$ADDR" ] || { echo "Could not find the drained manager (micro-lb-2) in the Swarm." >&2; exit 1; }
echo "micro-lb-2 Swarm/NetBird address: $ADDR (journal port $PORT)"

echo "1/3  Password"
if mumbai "sudo docker secret ls --format '{{.Name}}' | grep -qx journal_password"; then
  micro "sudo test -s /etc/market-journal/password" \
    || { echo "journal_password exists in Swarm but micro-lb-2 has no copy, and a secret can't be read back." >&2
         echo "Rotate: remove the stack's use of it, 'docker secret rm journal_password', run this again." >&2; exit 1; }
  echo "     journal_password exists, and micro-lb-2 has its copy"
else
  # Generated on Mumbai; the same bytes go into the Swarm secret and, through this pipe, to micro-lb-2.
  mumbai "p=\$(head -c 32 /dev/urandom | base64 | tr -dc 'A-Za-z0-9' | head -c 40); printf %s \"\$p\" | sudo docker secret create journal_password - >/dev/null && printf %s \"\$p\"" \
    | micro "sudo install -d -m 700 /etc/market-journal && sudo sh -c 'umask 077; cat > /etc/market-journal/password'"
  echo "     created journal_password (Swarm) and /etc/market-journal/password (micro-lb-2, root only)"
fi

echo "2/3  Journal container on micro-lb-2"
micro "sudo docker image inspect $IMAGE >/dev/null 2>&1 || sudo docker pull -q $IMAGE >/dev/null"
if micro "sudo docker ps --format '{{.Names}}' | grep -qx market_journal_micro"; then
  echo "     market_journal_micro is already running (left as is)"
else
  micro "sudo docker rm -f market_journal_micro >/dev/null 2>&1; sudo docker run -d --name market_journal_micro \
    --restart unless-stopped -p $ADDR:$PORT:6379 -v market_journal_micro:/data \
    -v /etc/market-journal/password:/run/secrets/journal_password:ro \
    --memory 160m --log-opt max-size=10m --log-opt max-file=3 --entrypoint sh $IMAGE -c \
    'umask 077; rm -f /tmp/auth.conf; printf \"requirepass %s\n\" \"\$(cat /run/secrets/journal_password)\" > /tmp/auth.conf && chown redis /tmp/auth.conf && exec docker-entrypoint.sh redis-server /tmp/auth.conf --appendonly yes --appendfsync always --save \"\" --maxmemory 64mb --maxmemory-policy noeviction' >/dev/null"
  echo "     started market_journal_micro on $ADDR:$PORT"
fi

echo "3/3  Reachable from both VMs? (a NOAUTH answer = reachable, password required)"
for vm in mumbai hyderabad; do
  r=$($vm "sudo docker run --rm $IMAGE redis-cli -h $ADDR -p $PORT ping 2>&1 | head -1")
  echo "     $vm: $r"
  case "$r" in *NOAUTH*) ;; *) echo "     $vm can't reach the journal on micro-lb-2." >&2; exit 1 ;; esac
done
echo
echo "Done. The deploy scripts use JOURNAL_MICRO_ADDR=$ADDR:$PORT (worked out the same way)."
