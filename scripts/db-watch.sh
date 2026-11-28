#!/usr/bin/env bash
# Live view of the trades databases on the cloud VMs. Read-only: changes nothing.
#
# Usage (Git Bash on Windows, or WSL; or double-click db-watch.cmd in the repo root, which opens all three):
#   scripts/db-watch.sh primary     the PRIMARY database, refreshed every second
#   scripts/db-watch.sh replica     the REPLICA database, refreshed every second
#   scripts/db-watch.sh delay       per trade: time from commit on the primary to visible on the replica
# Ctrl+C stops it. Which VM is primary is checked when it starts (run it again after a failover).
#
# What the views show: role, number of trades, a fingerprint of all order ids (same on both sides =
# the same trades), the WAL position (equal = the replica has applied everything), the replication
# link, and the latest 15 trades.
# How the delay is measured: every commit carries the primary's commit time; on the replica,
# pg_last_xact_replay_timestamp() returns it for the last transaction applied (= now visible).
# A loop checks it every 1 ms and notes the replica's clock when it changes. Both VMs keep their
# clocks on the same time server (within ~1-2 ms). A busy VM can delay a reading; trust the typical values.
set -uo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
declare -A KEY=([mumbai]="$MUMBAI_KEY" [hyderabad]="$HYDERABAD_KEY")
declare -A HOST=([mumbai]="$MUMBAI_HOST" [hyderabad]="$HYDERABAD_HOST")
declare -A NAME=([mumbai]=Mumbai [hyderabad]=Hyderabad)
MODE=${1:-}
case "$MODE" in primary|replica|delay) ;; *) sed -n '2,10p' "$0"; exit 1 ;; esac

# ---------------------------------------------------------------- runs on a VM: live view, every second
read -r -d '' VIEW <<'VIEW_EOF'
trap 'printf "\033[?25h\n"; exit 0' INT TERM HUP
printf '\033[?25l'
read -r -d '' SQL <<'SQL'
\pset footer off
select format('Role        : %s', case when pg_is_in_recovery()
         then E'\033[1;36mSTANDBY / REPLICA\033[0m  (read-only copy, gets every change from the primary)'
         else E'\033[1;32mPRIMARY\033[0m  (the API writes the trades here)' end);
select format('Trades      : %s rows    newest id: %s    newest stored at %s IST',
         count(*), coalesce(max(id)::text, '-'),
         coalesce(to_char(max(created_at) at time zone 'Asia/Kolkata', 'HH24:MI:SS.MS'), '-'))
  from trades;
select format('Fingerprint : %s   (same on both sides = exactly the same trades)',
         left(md5(coalesce(string_agg(order_id::text, ',' order by id), '')), 12))
  from trades;
select format('Position    : %s   (%s)',
         case when pg_is_in_recovery() then pg_last_wal_replay_lsn() else pg_current_wal_lsn() end,
         case when pg_is_in_recovery() then 'last change APPLIED here' else 'last change WRITTEN here' end);
select format('Sending to  : replica at %s  %s, %s  applied up to %s  bytes behind: %s  replay lag: %s',
         client_addr, state, upper(sync_state), replay_lsn,
         pg_wal_lsn_diff(pg_current_wal_lsn(), replay_lsn),
         coalesce(to_char(extract(epoch from replay_lag) * 1000, 'FM990.0') || ' ms', '0 ms (idle)'))
  from pg_stat_replication where not pg_is_in_recovery();
select E'Sending to  : \033[1;31mNOBODY - no replica connected right now\033[0m'
 where not pg_is_in_recovery() and not exists (select 1 from pg_stat_replication);
select format('Receiving   : from %s  %s   received up to %s', coalesce(sender_host, '?'), status, flushed_lsn)
  from pg_stat_wal_receiver where pg_is_in_recovery();
select E'Receiving   : \033[1;31mNOT connected to the primary\033[0m'
 where pg_is_in_recovery() and not exists (select 1 from pg_stat_wal_receiver);
\pset tuples_only off
\pset format aligned
\echo
\echo 'Latest 15 trades (stored = when the PRIMARY saved it; a replica shows the same value, it is an exact copy):'
select id, to_char(created_at at time zone 'Asia/Kolkata', 'HH24:MI:SS.MS') as "stored IST",
       left(trader_id::text, 8) as browser, side, symbol, price, api, left(region, 22) as "taken on VM"
  from trades order by id desc limit 15;
SQL
while :; do
  c=$(docker ps -q --filter name=market_pg_ | head -1)
  now=$(TZ=Asia/Kolkata date +%H:%M:%S.%3N)
  if [ -z "$c" ]; then
    name='-'
    body=$'\033[1;33mPostgres is not running on this VM right now\033[0m (restarting, re-copying from the primary, or the VM is drained). Retrying...'
  else
    name=$(docker inspect -f '{{index .Config.Labels "com.docker.swarm.service.name"}}' "$c" 2>/dev/null | sed 's/^market_//')
    body=$(printf '%s\n' "$SQL" | timeout 5 docker exec -i -u postgres -e PGOPTIONS='-c default_transaction_read_only=on' \
             "$c" psql -X -q -At -d trades 2>&1)
  fi
  printf '\033[H\033[J\033[1;7m %s  ·  %s  ·  %s IST  ·  refresh 1s  ·  Ctrl+C stops \033[0m\n\n%s\n' \
    "$(hostname)" "$name" "$now" "$body"
  sleep 1
done
VIEW_EOF

# ---------------------------------------------------------------- runs on the replica's VM: the delay per trade
read -r -d '' DELAY <<'DELAY_EOF'
DEADLINE=$(( $(date +%s) + 1800 ))   # safety limit: 30 minutes in all, reconnects included
now() { TZ=Asia/Kolkata date +%H:%M:%S; }
c=""
q() { docker exec -i -u postgres -e PGAPPNAME=db-watch-delay -e PGOPTIONS='-c default_transaction_read_only=on' "$c" psql -X -q -d trades "$@"; }
# Ctrl+C or closing the window must also end the loop INSIDE Postgres (docker exec doesn't pass signals on).
stop() { trap - EXIT INT TERM HUP
  [ -n "$c" ] && docker exec -u postgres "$c" psql -XAtq -d trades -c "select count(pg_terminate_backend(pid)) from pg_stat_activity where application_name = 'db-watch-delay' and pid <> pg_backend_pid()" >/dev/null 2>&1
  echo; echo "Stopped."; exit 0; }
off=$( (chronyc tracking 2>/dev/null || timedatectl timesync-status 2>/dev/null) | awk '/Offset/{print $2; exit}')
echo -e "\033[1;7m $(hostname) = REPLICA · commit on the primary -> visible here · Ctrl+C stops \033[0m"
echo "This VM's clock vs the time server: ${off:-unknown} (both VMs use the same time server, so they agree within ~1-2 ms)."
echo "Clicking inside this window PAUSES it (the title starts with 'Select'): press Esc to continue."
echo
trap stop EXIT INT TERM HUP
waiting=""
while [ "$(date +%s)" -lt "$DEADLINE" ]; do
  # Find Postgres again each time: a restart gives it a new container.
  c=$(docker ps -q --filter name=market_pg_ | head -1)
  r=""; [ -n "$c" ] && r=$(q -At -c 'select pg_is_in_recovery()' 2>/dev/null)
  if [ "$r" = f ]; then
    echo "$(now)  This VM's database is now the PRIMARY (a switch happened) -> moving to the new replica..."
    trap - EXIT; exit 3
  fi
  if [ "$r" != t ]; then
    [ -n "$waiting" ] || echo -e "$(now)  \033[1;33mThe replica is not answering (stopped or restarting). Waiting for it...\033[0m"
    waiting=1; sleep 2; continue
  fi
  if [ -n "$waiting" ]; then echo -e "$(now)  \033[1;32mThe replica is back. Measuring again.\033[0m"
  else echo "Place trades on the website now. One line per change applied here:"; fi
  waiting=""
q -c "DO \$\$
DECLARE
  last_ts timestamptz := pg_last_xact_replay_timestamp();
  ts timestamptz; seen timestamptz; d numeric; last_id bigint; new_id bigint; who text; what text;
  n int := 0; total numeric := 0; lo numeric; hi numeric;
BEGIN
  SELECT max(id) INTO last_id FROM trades;
  COMMIT;
  LOOP
    EXIT WHEN clock_timestamp() > to_timestamp($DEADLINE);   -- safety limit
    ts := pg_last_xact_replay_timestamp();
    IF ts IS DISTINCT FROM last_ts THEN
      seen := clock_timestamp();
      SELECT max(id) INTO new_id FROM trades;
      d := round(extract(epoch FROM seen - ts)::numeric * 1000, 2);
      IF new_id IS DISTINCT FROM last_id THEN
        SELECT left(trader_id::text, 8) INTO who FROM trades WHERE id = new_id;
        what := format('TRADE #%s (%s)', new_id, who);
        n := n + 1; total := total + d; lo := least(coalesce(lo, d), d); hi := greatest(coalesce(hi, d), d);
      ELSE
        what := '(other change)';
      END IF;
      RAISE NOTICE '% | committed on primary % | visible here % | delay % ms%', rpad(what, 25),
        to_char(ts AT TIME ZONE 'Asia/Kolkata', 'HH24:MI:SS.US'),
        to_char(seen AT TIME ZONE 'Asia/Kolkata', 'HH24:MI:SS.US'), lpad(d::text, 7),
        CASE WHEN new_id IS DISTINCT FROM last_id
             THEN format('   [trades: %s  min %s  avg %s  max %s ms]', n, lo, round(total / n, 2), hi) ELSE '' END;
      last_ts := ts; last_id := new_id;
    END IF;
    COMMIT;                 -- each check is its own short transaction (never holds up the replica)
    PERFORM pg_sleep(0.001);
  END LOOP;
END \$\$;" 2>&1 | sed -u -e 's/^NOTICE:  //' \
  -e '/terminating connection\|^CONTEXT:\|^PL\/pgSQL\|server closed\|probably means\|before or while\|connection to server\|^ERROR:  canceling\|^DETAIL:\|^HINT:/d' &
  wait
  # The loop ended: either the 30 minutes are up, or the connection to the replica was lost.
  [ "$(date +%s)" -lt "$DEADLINE" ] && { echo -e "$(now)  \033[1;33mLost the replica (it stopped or restarted). Waiting for it...\033[0m"; waiting=1; sleep 2; }
done
echo "Stopped after 30 minutes (safety limit). Run it again to continue."
trap - EXIT; exit 0
DELAY_EOF

# ---------------------------------------------------------------- on this PC
role_of() {   # t = replica, f = primary, empty = no answer
  "$SSH" -o ConnectTimeout=8 -o BatchMode=yes -o LogLevel=ERROR -i "${KEY[$1]}" "${HOST[$1]}" \
    'c=$(sudo docker ps -q --filter name=market_pg_ | head -1); [ -n "$c" ] && sudo docker exec -u postgres "$c" psql -XAtq -d trades -c "select pg_is_in_recovery()"' \
    2>/dev/null | tr -d '\r' | head -1
}
find_roles() {   # sets P (primary VM) and R (replica VM); fails if neither database answers
  case "$(role_of mumbai)" in
    f) P=mumbai R=hyderabad ;;
    t) P=hyderabad R=mumbai ;;
    *) case "$(role_of hyderabad)" in
         f) P=hyderabad R=mumbai ;;
         t) P=mumbai R=hyderabad ;;
         *) return 1 ;;
       esac ;;
  esac
}
# The live views stay on the VM they started on (they show its role every second; click db-watch.cmd
# again after a switch). The delay window follows the replica: after a switch, or a lost connection,
# it finds the roles again and reconnects.
while :; do
  if ! find_roles; then
    echo "$(date +%T)  Neither database answered (Mumbai, Hyderabad). Trying again in 5 s... (Ctrl+C stops)"
    sleep 5; continue
  fi
  case "$MODE" in
    primary) VM=$P; SCRIPT=$VIEW;  TITLE="DB watch - PRIMARY on ${NAME[$P]}" ;;
    replica) VM=$R; SCRIPT=$VIEW;  TITLE="DB watch - REPLICA on ${NAME[$R]}" ;;
    delay)   VM=$R; SCRIPT=$DELAY; TITLE="DB watch - DELAY ${NAME[$P]} to ${NAME[$R]}" ;;
  esac
  printf '\033]0;%s\007' "$TITLE"
  # Ship the script base64-encoded (no quoting trouble, nothing left on the VM); -t so Ctrl+C reaches it.
  "$SSH" -t -o ConnectTimeout=10 -o ServerAliveInterval=5 -o ServerAliveCountMax=3 -o LogLevel=ERROR \
    -i "${KEY[$VM]}" "${HOST[$VM]}" \
    "sudo bash -c \"\$(echo $(printf '%s\n' "$SCRIPT" | base64 | tr -d '\n') | base64 -d)\""
  rc=$?
  case "$rc" in
    3)   echo; echo "$(date +%T)  Roles switched: finding the new replica..." ;;
    255) echo; echo "$(date +%T)  Lost the connection to ${NAME[$VM]}. Reconnecting in 5 s... (Ctrl+C stops)"; sleep 5 ;;
    *)   exit "$rc" ;;
  esac
done
