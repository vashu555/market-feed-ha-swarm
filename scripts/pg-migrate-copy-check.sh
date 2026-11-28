#!/usr/bin/env bash
# Once per database, after the first deploy with Postgres: add trade_copy_safe(), the API's check
# before it confirms a trade it finds already stored. (Not in swarm/pg-init.sh on purpose: a change
# there means a new Swarm config, which restarts both Postgres servers.) Run against the PRIMARY;
# the standby gets it through replication. Safe to run again. Without it the API works as before.
#
# Usage (Git Bash on Windows, or WSL):   scripts/pg-migrate-copy-check.sh
#   For the local test Swarm:            DIND_PREFIX=lab- scripts/pg-migrate-copy-check.sh
set -euo pipefail
cd "$(dirname "$0")/.."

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

labels=$(vm mumbai "$D node ls -q | xargs $D node inspect --format '{{index .Spec.Labels \"region\"}} {{index .Spec.Labels \"pg-primary\"}}'")
P=$(echo "$labels" | awk '$2 == "yes" {print $1}')
case $P in mumbai|hyderabad) ;; *) echo "No VM (or more than one) holds the label pg-primary. Fix it first." >&2; exit 1 ;; esac
echo "Primary: pg_$P"

vm "$P" "c=\$($D ps -q --filter name=market_pg_$P | head -1); $D exec -i -u postgres \$c psql -v ON_ERROR_STOP=1 -XAq -d trades" <<'SQL'
CREATE OR REPLACE FUNCTION trade_copy_safe() RETURNS boolean
  LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT current_setting('synchronous_standby_names') = ''
        OR EXISTS (SELECT FROM pg_stat_replication
                   WHERE sync_state IN ('sync', 'quorum') AND flush_lsn >= pg_current_wal_flush_lsn())
$$;
REVOKE ALL ON FUNCTION trade_copy_safe() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION trade_copy_safe() TO market_app;
SELECT 'trade_copy_safe() = ' || trade_copy_safe();
SQL
