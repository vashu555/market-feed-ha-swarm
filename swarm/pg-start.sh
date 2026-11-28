#!/bin/sh
# Starts THIS VM's Postgres as PRIMARY or STANDBY. Runs on every container start (stack.yaml:
# services pg_mumbai and pg_hyderabad, image postgres:16 alpine), before Postgres itself.
#
# Two Postgres servers, one per VM. The primary takes the writes and streams every change to the
# standby. Who is primary is decided by the guard (swarm/guard.sh) and recorded in Swarm as the
# node label pg-primary=yes. This script only makes the safe choice for the data on this disk:
#
#   no data yet       -> the other server is primary?  copy its data, start as STANDBY
#                        PG_INIT_PRIMARY=1 and nobody answers?  create a new, empty PRIMARY
#                        otherwise wait (never create a second, empty database next to real data)
#   data of a standby -> start as STANDBY (it follows the other server by itself); if the guard
#                        left recopy.signal (it could no longer follow), copy fresh first
#   data of a primary -> the other server is primary now (a failover happened while this one was
#                        away)?  throw this copy away, copy fresh from it, start as STANDBY
#                        otherwise start as PRIMARY, READ-ONLY until the guard sees the label
#                        pg-primary=yes on this VM and allows writes (empties fence.conf)
set -eu
: "${PGDATA:?PGDATA must be set}"
PEER=${PG_PEER:?PG_PEER must be set (the other Postgres service, e.g. pg_hyderabad)}
INIT_PRIMARY=${PG_INIT_PRIMARY:-0}
export PGCONNECT_TIMEOUT=3
REPL_PW=$(cat /run/secrets/pg_repl_password)

log() { echo "pg-start[$PG_NAME]: $*"; }

# What the other server is: primary / standby / down
peer_role() {
  r=$(PGPASSWORD=$REPL_PW psql -h "$PEER" -U replicator -d postgres -XAtc \
        "select case when pg_is_in_recovery() then 'standby' else 'primary' end" 2>/dev/null) || r=down
  echo "${r:-down}"
}

# Copy the primary's data here (pg_basebackup). -R writes standby.signal and the primary's address,
# so Postgres starts as its standby. The previous copy is kept once as $PGDATA.old.
copy_from_peer() {
  log "copying the data from the primary ($PEER)"
  rm -rf "$PGDATA.old"
  [ -d "$PGDATA" ] && mv "$PGDATA" "$PGDATA.old"
  mkdir -p "$PGDATA" && chown postgres:postgres "$PGDATA" && chmod 700 "$PGDATA"
  PGPASSWORD=$REPL_PW su-exec postgres pg_basebackup -h "$PEER" -U replicator -D "$PGDATA" \
    -R -X stream -c fast
  log "copy done ($(du -sh "$PGDATA" | cut -f1))"
}

mkdir -p "$(dirname "$PGDATA")"
if [ ! -s "$PGDATA/PG_VERSION" ]; then
  while :; do
    role=$(peer_role)
    if [ "$role" = primary ]; then copy_from_peer; log "starting as STANDBY of $PEER"; break; fi
    if [ "$INIT_PRIMARY" = 1 ] && [ "$role" = down ]; then
      log "first start: creating a new, empty database as PRIMARY"; break   # docker-entrypoint runs initdb
    fi
    log "no data here; waiting for a primary at $PEER (it is: $role)"; sleep 5
  done
elif [ -f "$PGDATA/standby.signal" ]; then
  # recopy.signal: left by the guard when this standby could no longer follow the primary.
  if [ -f "$PGDATA/recopy.signal" ] && [ "$(peer_role)" = primary ]; then copy_from_peer; fi
  log "starting as STANDBY of $PEER"
else
  if [ "$(peer_role)" = primary ]; then
    log "$PEER became primary while this server was away -> this copy is out of date"
    copy_from_peer
    log "starting as STANDBY of $PEER"
  else
    echo "default_transaction_read_only = on" > "$PGDATA/fence.conf"
    chown postgres:postgres "$PGDATA/fence.conf"
    log "starting as PRIMARY, read-only until the guard confirms this VM holds pg-primary"
  fi
fi

exec docker-entrypoint.sh postgres
