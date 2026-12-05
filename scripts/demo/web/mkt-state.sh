#!/bin/bash
# Read-only state of the market Swarm as seen from THIS machine, for the web control panel.
# The machine-readable twin of ../mkt-view.sh: same checks, printed as tab-separated lines.
#   bash mkt-state.sh        -> one frame
#   bash mkt-state.sh loop   -> one frame every second, each ending with a line "@@END"
# panel.py keeps one SSH connection per machine open and reads these frames as they come.
# Every command has a time limit, so one stuck call can never stall the stream.
if [ "$1" = loop ]; then
  while :; do bash "$0" 2>/dev/null; echo "@@END"; sleep 1; done
fi
export LC_ALL=C
t() { timeout 3 "$@" 2>/dev/null; }
T=$'\t'
# CPU is a delta across this collection pass, not a lifetime average. No extra SSH call or sleep.
cpu_start=$(awk '/^cpu / {for(i=2;i<=9;i++) total+=$i; printf "%.0f %.0f\n", total, $5+$6}' /proc/stat)
read -r uptime_start _ < /proc/uptime

echo "me${T}$(hostname)${T}$(t docker node inspect self --format '{{index .Spec.Labels "region"}}')${T}$(date +%s)"
# Docker itself, separately from the Swarm: "active" = in the Swarm; empty = Docker is not answering.
# (A manager back from a network cut can run fine while it still sees no Swarm Leader.)
echo "docker${T}$(t docker info --format '{{.Swarm.LocalNodeState}}')"
# Cut off from the cluster by the panel's "Crash" button (mkt-crash.sh)?
iptables -S 2>/dev/null | grep -q -- '--comment mkt-crash' && echo "crashed"
# Cluster view (any manager can answer; empty when there is no Leader or Docker is stopped)
t docker node ls --format "node${T}{{.Hostname}}${T}{{.Status}}${T}{{.Availability}}${T}{{.ManagerStatus}}${T}{{.Self}}"
t docker service ls --filter name=market_ --format "svc${T}{{.Name}}${T}{{.Mode}}${T}{{.Replicas}}"
t docker stack ps market --filter desired-state=running --format "task${T}{{.Name}}${T}{{.Node}}${T}{{.CurrentState}}"
# This machine only
t docker ps --filter name=market_ --format "ctr${T}{{.Names}}${T}{{.Status}}"

if t docker ps -q --filter name=market_haproxy | grep -q .; then
  # HAProxy's API slots: name, status (UP / DOWN / "MAINT (resolution)" = spare slot), pool.
  # api_local = this VM's APIs (used first); api_remote = the other VM's APIs (backup).
  # Each API appears in both pools: UP in the one that matches its VM, DOWN in the other.
  curl -s -m 1 "http://127.0.0.1:18404/stats;csv" \
    | awk -F, -v OFS="$T" '($1=="api_local" || $1=="api_remote") && $2!="BACKEND" {print "slot", $2, $18, $1}'
  # What the guard sees: "ok local=2 backup=2" or "no-backends ..." (empty = HAProxy not answering)
  echo "lb${T}$(curl -s -m 1 http://127.0.0.1:18080/lb-health)"
  U=http://127.0.0.1:18080
else
  # No HAProxy here (the voter): read the feed through the Leader's HAProxy over NetBird.
  LEADER=$(t docker node ls --filter role=manager -q | xargs -r timeout 3 docker node inspect \
           --format '{{.ManagerStatus.Leader}} {{.ManagerStatus.Addr}}' 2>/dev/null | awk '$1=="true"{split($2,a,":"); print a[1]}')
  U=http://${LEADER:-127.0.0.1}:18080
fi

if t docker ps -q --filter name=market_tunnel | grep -q .; then
  if t docker ps -q --filter name=market_tunnel --filter status=paused | grep -q .; then
    echo "tunnelpaused"                       # paused by the guard: Cloudflare is not sending users here
    echo "tunnel${T}0"
  else
    rc=$(curl -s -m 1 http://127.0.0.1:20290/ready | grep -o '"readyConnections":[0-9]*' | cut -d: -f2)
    echo "tunnel${T}${rc:-0}"
  fi
fi

# Trades database on THIS VM (pg_mumbai or pg_hyderabad), one tab-separated line:
#   pg  <service>  <primary|standby>  <read_only on|off>  <synchronous_standby_names>  <standbys streaming>  <trades>  <wal receiver status>
# Empty answer = Postgres is still starting (or copying the primary's data).
pgc=$(t docker ps -q --filter name=market_pg_ | head -1)
if [ -n "$pgc" ]; then
  q="select case when pg_is_in_recovery() then 'standby' else 'primary' end, current_setting('default_transaction_read_only'),
     current_setting('synchronous_standby_names'), (select count(*) from pg_stat_replication where state = 'streaming'),
     (select count(*) from trades), coalesce((select status from pg_stat_wal_receiver limit 1), '')"
  r=$(t docker exec -u postgres "$pgc" psql -XAtq -F "$T" -d trades -c "$q")
  echo "pg${T}$(t docker inspect -f '{{index .Config.Labels "com.docker.swarm.service.name"}}' "$pgc")${T}${r:-starting}"
fi
# Which VM holds the Swarm label pg-primary=yes (the one allowed to take writes). Needs the Leader.
t docker node inspect $(t docker node ls -q) --format "pglabel${T}{{.Description.Hostname}}${T}{{index .Spec.Labels \"pg-primary\"}}" \
  | awk -F"$T" '$3 == "yes"'
# The guard's database decisions from the last 2 minutes (promote, read-only, synchronous on/off, re-copy).
gc=$(t docker ps -q --filter name=market_guard | head -1)
[ -n "$gc" ] && t docker logs --since 2m "$gc" \
  | grep -E 'Postgres|PROMOTED|SYNCHRONOUS|ASYNCHRONOUS|standby|promotion|pg-primary|pg_' | tail -8 | sed "s/^/glog${T}/"

# One request through HAProxy: which API answered, which HAProxy, latest tick it has seen.
resp=$(curl -s -m 1 -D - "$U/whoami" | tr -d '\r')
lb=$(printf '%s\n' "$resp" | awk -F': ' 'tolower($1)=="x-lb-node"{print $2}')
body=$(printf '%s\n' "$resp" | tail -1 | tr -d '\t')
echo "feed${T}${lb}${T}${body}"

t docker events --since 3m --until "$(date +%s)" --filter type=container \
  --filter event=start --filter event=die --filter event=health_status \
  --format "ev${T}{{.Time}}${T}{{.Action}}${T}{{.Actor.Attributes.name}}" | grep "${T}market_" | tail -6

echo "peers${T}$(t netbird status | grep 'Peers count' | sed 's/Peers count: //')"

# Host resources for ALL three machines, independent of Docker/Swarm health.
# df skips pseudo/container/snap filesystems; include local mounted data volumes, not just /.
# A failed read emits no measurement (the panel shows unknown, never a fabricated zero).
LC_ALL=C timeout 3 df -l -k --output=fstype,size,used,avail,pcent,ipcent,target \
  -x tmpfs -x devtmpfs -x overlay -x squashfs -x iso9660 -x efivarfs 2>/dev/null \
  | awk 'BEGIN {OFS="\t"} NR>1 && $2 ~ /^[0-9]+$/ {
      mount=substr($0,index($0,$7)); gsub(/%/,"",$5); gsub(/%/,"",$6);
      print "resource_disk", $1, $2, $3, $4, $5, $6, mount
    }'
awk 'BEGIN {OFS="\t"}
  /^MemTotal:/ {total=$2} /^MemAvailable:/ {avail=$2; have=1}
  /^SwapTotal:/ {swap=$2} /^SwapFree:/ {free=$2}
  END {if(total>0 && have) print "resource_mem",total,avail,swap,free}' /proc/meminfo
read -r uptime_end _ < /proc/uptime
read -r load1 load5 load15 _ < /proc/loadavg
awk -v prev="$cpu_start" -v start="$uptime_start" -v end="$uptime_end" \
    -v l1="$load1" -v l5="$load5" -v l15="$load15" '
  BEGIN {OFS="\t"; split(prev,p," "); percent=""}
  /^cpu / {for(i=2;i<=9;i++) total+=$i; idle=$5+$6;
    delta=total-p[1]; busy=delta-(idle-p[2]);
    if (delta>0 && busy>=0 && busy<=delta && end>start) percent=sprintf("%.1f",100*busy/delta)}
  /^cpu[0-9]+ / {cores++}
  END {print "resource_cpu",percent,end-start,cores,l1,l5,l15,end}' /proc/stat
printf 'resource_at\t%s\n' "$(date +%s)"
