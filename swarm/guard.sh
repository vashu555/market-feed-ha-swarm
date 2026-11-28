#!/bin/sh
# Tunnel guard + self-fencing. One per VM (stack.yaml: service "guard", mode: global),
# on the host network, with the Docker socket. Runs in the official docker CLI image
# (Alpine: busybox sh, wget, timeout). Logs: sudo docker service logs market_guard
#
# 1. TUNNEL GUARD - "the gate closes when the shop closes"
#    Cloudflare only sees the tunnel connector, not HAProxy behind it. If THIS VM's HAProxy can't
#    serve (no answer, or /lb-health = 503) for 3 checks in a row, pause THIS VM's connector: its
#    link to Cloudflare goes silent and Cloudflare sends everyone to the other VM, exactly as if
#    this VM were switched off. After 2 good checks, unpause it.
#    Never takes out the last entrance: if no other VM's HAProxy is healthy either, the connector
#    stays up (an error page is still better than no site at all).
#
# 2. SELF-FENCING - "only ONE writable database"
#    (Until v5 this also stopped Redis and the generator on a cut-off VM. Since v6 every VM runs its
#    own generator and they print identical prices, so that is no longer needed or wanted.)
#    If this manager sees no Swarm Leader, it may be cut off and in the minority, and the majority
#    side may promote its standby. So a Postgres PRIMARY here is made read-only after 5 s. Even before
#    that it cannot confirm a trade: it is synchronous, and its standby (on the majority side) no
#    longer answers it. So a cut-off primary never confirms a trade the other side doesn't have.
#
# 3. POSTGRES FAILOVER - "one primary, chosen by the Swarm majority"
#    Each VM runs one Postgres (pg_<region>); the node label pg-primary=yes says which one is the
#    primary. Swarm's 3 managers keep that label, so only the majority side can change it: Swarm is
#    the referee, no etcd needed.
#    - Primary here and the label is on this VM: writes allowed (fence.conf emptied), and
#      SYNCHRONOUS while the standby is streaming: a trade is confirmed only once it is on both
#      VMs' disks, so a failover can never lose a confirmed trade. If Swarm says the standby is
#      gone (its VM Down, or its task not running), switch to asynchronous so trading continues;
#      a VM marked Down counts even while its (dead) link still looks alive.
#    - Primary here but the label is NOT on this VM (an old primary): made read-only at once;
#      restarted as soon as the other VM's Postgres is the primary, so it re-copies as standby.
#    - Standby here: promoted as soon as BOTH hold:
#        its link to the primary has dropped (watched inside Postgres every 0.05 s), or Swarm marks
#        the primary's VM Down (a crashed VM leaves the link looking alive for 60 s; asked every 1 s),
#        Swarm (the majority) CONFIRMS the primary is gone: its Postgres task isn't running, or
#        its VM is Down. "Can't reach it" alone is never enough (that may be a broken link), and
#        no answer from Swarm counts as "not confirmed" (no Leader = no promotion).
#      Then: label moved to this VM, standby promoted, asynchronous at once (its standby is gone).
#      A stopped Postgres is replaced in ~0.5 s. The old primary re-copies itself as a standby
#      when it comes back (swarm/pg-start.sh).
#      The Postgres part runs in its own fast loop (pg_loop), next to the 1 s tunnel/fencing loop.
set -uf            # -f: no filename expansion (synchronous_standby_names can be "*")
CHECK_EVERY=1     # seconds between tunnel/fencing checks
BAD_AFTER=3        # failed checks in a row before pausing the tunnel connector
GOOD_AFTER=2       # good checks in a row before resuming it
FENCE_AFTER=20     # seconds without a Swarm Leader before logging that this VM is cut off
PG_FENCE_AFTER=5   # seconds without a Swarm Leader before a Postgres primary here goes read-only
PG_EVERY=0.2       # seconds between Postgres checks while something is changing
PG_EVERY_PRIMARY=0.5   # ... on a healthy primary
PG_WATCH=1         # a healthy standby watches its link inside Postgres for this long per check
PG_SWARM_WAIT=10   # link down but Swarm still says "running": keep asking Swarm this long before
                   # checking whether it is only a broken link
ME=${NODE_NAME:-$(hostname)}
bad=0; good=0; lost_since=0; fenced=0; warned=0
pg_down_since=0; pg_down_cs=0; stuck_since=0; pg_said=""; pg_pause=$PG_EVERY; why=""; PGC=""; pg_from=""

log() { echo "$(date -u +%H:%M:%S) guard[$ME] $*"; }
now_cs() { read -r up _ < /proc/uptime; echo "${up%.*}${up#*.}"; }    # monotonic, in 1/100 s
# Log a Postgres message only when it differs from the last one (the checks run every second).
pg_log() { [ "$1" = "$pg_said" ] || { log "$1"; pg_said=$1; }; }
lb_ok() { wget -q -T 1 -O /dev/null "http://$1:18080/lb-health" 2>/dev/null; }

# Is any OTHER active VM's HAProxy able to serve? (asked over NetBird, at the address Swarm uses)
other_vm_ok() {
  for id in $(timeout 4 docker node ls --format '{{.Self}} {{.Availability}} {{.ID}}' 2>/dev/null \
              | awk '$1=="false" && $2=="Active" {print $3}'); do
    addr=$(timeout 3 docker node inspect --format '{{.Status.Addr}}' "$id" 2>/dev/null)
    [ -n "$addr" ] && lb_ok "$addr" && return 0
  done
  return 1
}

# ---- Postgres helpers (all run against THIS VM's Postgres container) ----
pg_container() { docker ps -q --filter "label=com.docker.swarm.service.name=market_pg_$MY_REGION" | head -1; }
pgq() { docker exec -u postgres "$PGC" psql -XAtq -d postgres -c "$1" 2>/dev/null; }
pg_fence() {    # read-only, and drop the API connections so they look for the primary again
  docker exec -u postgres "$PGC" sh -c 'echo "default_transaction_read_only = on" > "$PGDATA/fence.conf" && pg_ctl reload -s' \
    && pgq "select count(pg_terminate_backend(pid)) from pg_stat_activity where usename = 'market_app'" >/dev/null
}
pg_unfence() { docker exec -u postgres "$PGC" sh -c ': > "$PGDATA/fence.conf" && pg_ctl reload -s'; }   # empty = writes allowed
# The pg-primary label of this VM. Fails when no Swarm Leader answers.
label_here() { timeout 3 docker node inspect "$MY_NODE" --format '{{index .Spec.Labels "pg-primary"}}' 2>/dev/null; }

# This VM's node id and region label (mumbai / hyderabad), and the VM + region of the other Postgres.
MY_NODE=""; MY_REGION=""; PEER_REGION=""; PEER_NODE=""
find_regions() {
  MY_NODE=$(docker info --format '{{.Swarm.NodeID}}' 2>/dev/null)
  MY_REGION=$(docker node inspect "$MY_NODE" --format '{{index .Spec.Labels "region"}}' 2>/dev/null)
  [ -n "$MY_REGION" ] || return 1
  for id in $(docker node ls -q 2>/dev/null); do
    r=$(docker node inspect "$id" --format '{{index .Spec.Labels "region"}}' 2>/dev/null)
    if [ -n "$r" ] && [ "$r" != "$MY_REGION" ]; then PEER_REGION=$r; PEER_NODE=$id; fi
  done
  [ -n "$PEER_NODE" ]
}

# Does Swarm (the majority) CONFIRM the other Postgres is gone: no running task, or its VM Down?
# Sets $why for the log. Fails when Swarm doesn't answer (no Leader): that is never a "yes".
peer_gone() {
  tasks=$(timeout 3 docker service ps "market_pg_$PEER_REGION" --filter desired-state=running \
            --format '{{.CurrentState}}' 2>/dev/null) || return 1
  if ! printf '%s\n' "$tasks" | grep -q '^Running'; then why="its Postgres is not running"; return 0; fi
  node_state=$(timeout 3 docker node inspect "$PEER_NODE" --format '{{.Status.State}}' 2>/dev/null) || return 1
  [ "$node_state" = down ] && { why="its VM is Down"; return 0; }
  return 1
}

# Primary here: wait for the standby on every commit while it streams (synchronous); stop waiting
# only when Swarm confirms the standby is gone. If it is merely unreachable (a broken link), keep
# waiting: trading pauses rather than confirming trades that only one VM has.
#   $1 = standbys streaming from here, $2 = synchronous_standby_names now
pg_sync() {
  if [ "$1" -gt 0 ]; then
    want='*'
    # A crashed standby VM closes no connection: it keeps looking "streaming" for 60 s
    # (wal_sender_timeout) while every trade waits for its copy. Swarm notices sooner.
    if [ "$(timeout 3 docker node inspect "$PEER_NODE" --format '{{.Status.State}}' 2>/dev/null)" = down ]; then
      want=''; why="its VM is Down, though its link still looked alive"
    fi
  elif [ -z "$2" ]; then return 0          # already asynchronous, and still no standby
  elif peer_gone; then want=''
  else return 0; fi
  [ "$2" = "$want" ] && return 0
  pgq "alter system set synchronous_standby_names = '$want'" >/dev/null && pgq "select pg_reload_conf()" >/dev/null || return 0
  if [ "$want" = '*' ]; then log "standby pg_$PEER_REGION is streaming -> SYNCHRONOUS: a trade is confirmed only once it is on both VMs"
  else log "standby pg_$PEER_REGION is gone ($why) -> ASYNCHRONOUS so trading continues on this VM alone"; fi
}

# A healthy standby: wait INSIDE Postgres (at most PG_WATCH s) for its link to the primary to drop,
# so a stopped primary is noticed within ~0.05 s, with one docker exec per second instead of twenty.
# (pg_stat_wal_receiver reads live shared memory, so it changes within this one statement.)
pg_wait_link() {
  timeout $((PG_WATCH + 3)) docker exec -u postgres "$PGC" psql -XAtq -d postgres -c "DO \$\$ BEGIN
    FOR i IN 1..$((PG_WATCH * 20)) LOOP
      EXIT WHEN NOT EXISTS (SELECT FROM pg_stat_wal_receiver WHERE status = 'streaming');
      PERFORM pg_sleep(0.05);
    END LOOP; END \$\$" >/dev/null 2>&1
}

pg_promote_here() {
  t_swarm=$(( ($(now_cs) - pg_down_cs) * 10 ))
  # The label moves first: off the other VM, then onto this one. Both need the Swarm majority.
  docker node update --label-rm pg-primary "$PEER_NODE" >/dev/null 2>&1
  docker node update --label-add pg-primary=yes "$MY_NODE" >/dev/null 2>&1 \
    || { log "could not set the label pg-primary here (no Swarm majority?) -> not promoting"; return 0; }
  t_label=$(( ($(now_cs) - pg_down_cs) * 10 ))
  # One call: asynchronous from its first moment as primary (its standby is gone, so no trade may
  # wait for it), then promote and wait until it accepts writes.
  if docker exec -u postgres "$PGC" psql -XAtq -d postgres -c "alter system set synchronous_standby_names = ''" \
       -c "select pg_reload_conf()" -c "select pg_promote(true, 30)" 2>/dev/null | tail -1 | grep -qx t; then
    took=$(( ($(now_cs) - pg_down_cs) * 10 ))
    log "PROMOTED: Postgres here is the new primary, $took ms after ${pg_from:-the link to pg_$PEER_REGION dropped} ($why; Swarm confirmed at $t_swarm ms, label moved at $t_label ms)"
    pg_down_since=0; pg_said=""; pg_pause=$PG_EVERY; pg_from=""
  else
    log "promotion failed; will retry"
  fi
}

pg_check() {
  pg_pause=$PG_EVERY
  [ -n "$PEER_NODE" ] || find_regions || { pg_pause=2; return 0; }
  [ -n "$PGC" ] || PGC=$(pg_container)
  [ -n "$PGC" ] || { pg_down_since=0; pg_pause=1; return 0; }              # no Postgres here (yet)
  # One query: role, read-only?, link from the primary (standby), standbys streaming (primary), sync
  state=$(pgq "select case when pg_is_in_recovery() then 'standby' else 'primary' end,
                      current_setting('default_transaction_read_only'),
                      (select count(*) from pg_stat_wal_receiver where status = 'streaming'),
                      (select count(*) from pg_stat_replication where state = 'streaming'
                         and application_name <> 'pg_basebackup'),   -- a re-copy is not a standby yet
                      current_setting('synchronous_standby_names')" | tr '|' ' ')
  [ -n "$state" ] || { PGC=""; pg_pause=1; return 0; }        # restarting, or a new container: find it again
  set -- $state
  role=$1; ro=$2; rcv=$3; snd=$4; sync=${5:-}

  if [ "$role" = primary ]; then
    pg_down_since=0; pg_pause=$PG_EVERY_PRIMARY
    label=$(label_here) || return 0                         # no Swarm Leader: change nothing here
    if [ "$label" = yes ]; then
      [ "$ro" = on ] && pg_unfence && log "Postgres here is the primary (label pg-primary on this VM) -> writes allowed"
      pg_said=""
      pg_sync "$snd" "$sync"
    elif [ "$ro" = off ]; then
      pg_fence && log "Postgres here acts as primary but the label pg-primary is on the other VM -> made read-only"
    elif docker exec "$PGC" sh -c 'PGPASSWORD=$(cat /run/secrets/pg_repl_password) psql -h "$PG_PEER" -U replicator -d postgres -XAtc "select not pg_is_in_recovery()"' 2>/dev/null | grep -qx t; then
      # The other VM's Postgres is the primary: restart this one; on start it re-copies as standby.
      docker stop -t 20 "$PGC" >/dev/null 2>&1 && log "pg_$PEER_REGION is the primary -> restarted this old primary so it re-copies as standby"
      PGC=""
    else
      pg_log "Postgres here is an old primary, kept read-only (the other VM holds pg-primary)"
    fi
    return 0
  fi

  # Standby here, streaming from the primary: all well. Watch the link until it drops.
  if [ "$rcv" = 1 ]; then
    [ "$pg_down_since" = 0 ] || log "standby here is receiving from pg_$PEER_REGION again"
    pg_down_since=0; stuck_since=0; pg_said=""
    pg_wait_link
    pg_pause=0
    # A crashed or cut-off VM sends no "connection closed", so the link keeps looking alive until
    # Postgres's own timeout (wal_receiver_timeout, 60 s). Swarm notices sooner (~10-15 s, ~45 s if
    # it was the Leader): so also ask Swarm, once per watch, whether the primary's VM is Down.
    if [ "$(timeout 3 docker node inspect "$PEER_NODE" --format '{{.Status.State}}' 2>/dev/null)" = down ]; then
      pg_down_since=$(date +%s); pg_down_cs=$(now_cs); why="its VM is Down"
      pg_from="Swarm marked pg_$PEER_REGION's VM Down"
      log "standby here: Swarm marks the VM of pg_$PEER_REGION Down (the link still looked alive) -> promoting"
      pg_promote_here
    fi
    return 0
  fi
  # The link has dropped (or never came up). Promote the moment Swarm confirms the primary is gone.
  now=$(date +%s)
  if [ "$pg_down_since" = 0 ]; then
    pg_down_since=$now; pg_down_cs=$(now_cs)
    log "standby here lost its link to pg_$PEER_REGION -> promoting only if Swarm confirms it is gone"
  fi
  if peer_gone; then pg_promote_here; return 0; fi
  # Swarm says it is still running: usually it is just stopping or restarting and Swarm hears of it
  # a moment later, so keep asking. Only after a while look closer (no slow lookups meanwhile).
  [ $((now - pg_down_since)) -lt "$PG_SWARM_WAIT" ] && return 0
  pg_pause=1
  if timeout 3 docker exec "$PGC" pg_isready -q -t 1 -h "pg_$PEER_REGION" 2>/dev/null; then
    # The primary answers, but this standby doesn't receive its changes (e.g. it was away so long
    # that the primary no longer has the changes it missed): copy everything again.
    [ "$stuck_since" = 0 ] && { stuck_since=$now; log "standby here is not receiving changes from pg_$PEER_REGION; re-copying in 60s if that continues"; }
    if [ $((now - stuck_since)) -ge 60 ]; then
      docker exec -u postgres "$PGC" sh -c 'touch "$PGDATA/recopy.signal"' && docker stop -t 20 "$PGC" >/dev/null 2>&1 \
        && log "standby here still not receiving -> restarted it to copy everything again from pg_$PEER_REGION"
      stuck_since=0; PGC=""
    fi
  else
    pg_log "Postgres primary pg_$PEER_REGION unreachable from here, but Swarm says it is running -> a broken link, NOT promoting"
  fi
}

pg_loop() {
  while :; do
    pg_check
    [ "$pg_pause" = 0 ] || sleep "$pg_pause"
  done
}

log "started: checking http://127.0.0.1:18080/lb-health every ${CHECK_EVERY}s; Postgres failover in its own loop"
pg_loop & PG_PID=$!
while :; do
  # The Postgres loop must always run; if it ever ended, start it again.
  kill -0 "$PG_PID" 2>/dev/null || { log "Postgres loop had stopped -> started again"; pg_loop & PG_PID=$!; }

  # ---- 1. tunnel guard ----
  if lb_ok 127.0.0.1; then good=$((good + 1)); bad=0; else bad=$((bad + 1)); good=0; fi
  for c in $(docker ps -q --filter name=market_tunnel.); do
    if [ "$(docker inspect -f '{{.State.Paused}}' "$c" 2>/dev/null)" = true ]; then
      if [ "$good" -ge "$GOOD_AFTER" ]; then
        docker unpause "$c" >/dev/null 2>&1 && log "HAProxy here is healthy again -> tunnel connector resumed"
      fi
    elif [ "$bad" -ge "$BAD_AFTER" ]; then
      if other_vm_ok; then
        docker pause "$c" >/dev/null 2>&1 && { log "HAProxy here can't serve -> tunnel connector paused; Cloudflare sends users to the other VM"; warned=0; }
      elif [ "$warned" = 0 ]; then
        log "HAProxy here can't serve, but no other VM can either -> keeping this tunnel connector up"; warned=1
      fi
    fi
  done

  # ---- 2. self-fencing (Postgres only) ----
  # Redis and the generator are NOT stopped any more on a cut-off VM: every VM runs its own, and they
  # print identical prices (generator/main.py), so two "exchanges" side by side are the design.
  if timeout 5 docker node ls -q >/dev/null 2>&1; then
    [ "$fenced" = 1 ] && log "Swarm Leader visible again"
    lost_since=0; fenced=0
    [ -n "$MY_REGION" ] || find_regions
  else
    now=$(date +%s); [ "$lost_since" = 0 ] && lost_since=$now
    if [ $((now - lost_since)) -ge "$FENCE_AFTER" ] && [ "$fenced" = 0 ]; then
      log "no Swarm Leader for ${FENCE_AFTER}s: this VM is cut off (its prices keep running; a Postgres primary here is read-only)"
      fenced=1
    fi
    # A Postgres primary here stops taking writes once it has had no Leader for 5 s, as the majority
    # side may then be promoting its standby. (It can't confirm trades anyway: it is synchronous and
    # its standby is out of reach.) Harmless if the Leader returns: the Postgres loop lifts it again
    # if this VM still holds pg-primary. (MY_REGION is known once this VM has seen the Leader.)
    if [ $((now - lost_since)) -ge "$PG_FENCE_AFTER" ] && [ -n "$MY_REGION" ] && PGC=$(pg_container) && [ -n "$PGC" ] \
       && [ "$(pgq "select pg_is_in_recovery()::text || current_setting('default_transaction_read_only')")" = falseoff ]; then
      pg_fence && log "no Swarm Leader for ${PG_FENCE_AFTER}s -> Postgres primary here made read-only (the other VM may take over)"
    fi
  fi
  sleep "$CHECK_EVERY"
done
