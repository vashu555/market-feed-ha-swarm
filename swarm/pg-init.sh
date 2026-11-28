#!/bin/sh
# Runs ONCE, when the first primary creates its empty database (docker-entrypoint.sh sources the
# files in /docker-entrypoint-initdb.d). The standby never runs it: it copies everything, these
# settings included, from the primary.
# (Sourced, not run, by docker-entrypoint.sh, which already stops on any error; no "set" here,
#  it would change that script's own options.)
APP_PW=$(cat /run/secrets/pg_password)
REPL_PW=$(cat /run/secrets/pg_repl_password)

# --- users and the trades table ---
psql -v ON_ERROR_STOP=1 -X -U postgres -d postgres -v app_pw="$APP_PW" -v repl_pw="$REPL_PW" <<'SQL'
-- The standby logs in as "replicator" to stream changes; the APIs log in as "market_app".
CREATE ROLE replicator WITH LOGIN REPLICATION PASSWORD :'repl_pw';
CREATE ROLE market_app WITH LOGIN PASSWORD :'app_pw';
CREATE DATABASE trades;
SQL

psql -v ON_ERROR_STOP=1 -X -U postgres -d trades <<'SQL'
CREATE TABLE trades (
    id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id    uuid          NOT NULL UNIQUE,   -- made by the browser per click: a retry can't add a 2nd trade
    trader_id   uuid          NOT NULL,          -- anonymous id kept in the browser (not a login)
    symbol      text          NOT NULL CHECK (symbol IN ('NIFTY', 'BANKNIFTY', 'RELIANCE')),
    side        text          NOT NULL CHECK (side IN ('BUY', 'SELL')),
    price       numeric(12,2) NOT NULL,          -- set by the API: the ask for BUY, the bid for SELL
    tick_seq    bigint        NOT NULL,          -- the tick that price came from
    tick_time   timestamptz   NOT NULL,
    shown_price numeric(12,2),                   -- what the page showed when clicked (for comparison only)
    api         text          NOT NULL,          -- which API took the order (api-2)
    region      text          NOT NULL,          -- on which VM
    created_at  timestamptz   NOT NULL DEFAULT now()
);
CREATE INDEX trades_by_trader ON trades (trader_id, created_at DESC);
-- The API may only add and read trades: no UPDATE, DELETE or schema changes.
GRANT CONNECT ON DATABASE trades TO market_app;
GRANT SELECT, INSERT ON trades TO market_app;
SQL

# --- who may connect, and how ---
# Superuser "postgres" only from inside the container (local socket); never over the network.
cat > "$PGDATA/pg_hba.conf" <<'HBA'
local all         all                      trust
host  replication replicator all           scram-sha-256
host  all         postgres   all           reject
host  all         all        all           scram-sha-256
HBA

# --- settings (copied to the standby with the data) ---
cat >> "$PGDATA/postgresql.conf" <<'CONF'

# ---- market lab (swarm/pg-init.sh) ----
listen_addresses = '*'
# Keep at most ~256 MB of change log for a standby that falls behind (no replication slot, so the
# log can never fill the disk; a standby further behind copies everything again on its next start).
wal_keep_size = 256MB
max_wal_size = 256MB
# The guard (swarm/guard.sh) makes a primary read-only by writing this file, and lifts it by
# emptying it. Read on every start and on reload.
include_if_exists = 'fence.conf'
CONF
: > "$PGDATA/fence.conf"
