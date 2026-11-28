#!/usr/bin/env bash
# Live logs of the whole lab in ONE window, from all three machines. Read-only: changes nothing.
#
# Usage (Git Bash on Windows, or WSL; or double-click live-logs.cmd in the repo root):
#   scripts/live-logs.sh                      everything, new lines only
#   scripts/live-logs.sh --since 10m          start with the last 10 minutes
#   scripts/live-logs.sh guard tunnel         only these services (api generator redis haproxy guard tunnel)
#   scripts/live-logs.sh --all                also the routine noise hidden by default
#   scripts/live-logs.sh --no-swarm           leave out the Swarm lines
# Ctrl+C stops it (the remote log readers stop too).
#
# One line per event:   03:10:01  HYD    guard        HAProxy here can't serve -> tunnel connector paused ...
#                       time(UTC) machine  service      message
#
# What it merges:
#   - each market service's logs from BOTH VMs: `docker service logs`, read through one manager
#     (the first that answers: Mumbai, then Hyderabad, then the micro VM)
#   - SWARM events from that manager: services updated, nodes down/up, configs and secrets
#   - each manager's Docker journal (all 3 machines), filtered to elections and lost nodes
# Hidden unless --all: API health checks (/health, /whoami), the guard's /lb-health checks,
# stats-page and /metrics polls. Everything a user does, and every error, is still shown.
set -uo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=/dev/null
source scripts/.env
SSH=${SSH_BIN:-ssh}
MUM=${MUMBAI_NODE:-instance-20260319-0225}
HYD=${HYDERABAD_NODE:-oci-hyderabad}
MIC=${MICRO_NODE:-micro-lb-2}

ALL=0 SWARM=1 SINCE="" SERVICES=""
while [ $# -gt 0 ]; do
  case "$1" in
    --all) ALL=1 ;;
    --no-swarm) SWARM=0 ;;
    --since) SINCE=${2:?--since needs a value such as 10m or 1h}; shift ;;
    api|generator|redis|haproxy|guard|tunnel) SERVICES="$SERVICES $1" ;;
    -h|--help) sed -n '2,22p' "$0"; exit 0 ;;
    *) echo "Unknown option: $1 (see --help)" >&2; exit 1 ;;
  esac
  shift
done
SERVICES=${SERVICES:-api generator redis haproxy guard tunnel}

declare -A KEY=([mumbai]="$MUMBAI_KEY" [hyderabad]="$HYDERABAD_KEY" [micro]="$MICRO_KEY")
declare -A HOST=([mumbai]="$MUMBAI_HOST" [hyderabad]="$HYDERABAD_HOST" [micro]="$MICRO_HOST")
declare -A TAG=([mumbai]=MUM [hyderabad]=HYD [micro]=MICRO)
# -tt gives the remote side a terminal, so closing this window also stops the remote readers.
on() { local vm=$1; shift; "$SSH" -tt -o ConnectTimeout=6 -o ServerAliveInterval=15 -o LogLevel=ERROR -i "${KEY[$vm]}" "${HOST[$vm]}" "$@"; }

# Run a bash script on a machine without quoting trouble: ship it base64-encoded.
remote() { local vm=$1 script=$2; on "$vm" "echo $(printf '%s' "$script" | base64 | tr -d '\n') | base64 -d | bash"; }

fmt() {   # turns the raw streams into one aligned, coloured line per event
  awk -v all="$ALL" -v mum="$MUM" -v hyd="$HYD" -v mic="$MIC" '
    function host(n) { return n == mum ? "MUM" : n == hyd ? "HYD" : n == mic ? "MICRO" : n }
    function out(color, t, m, who, msg) {
      printf "\033[%sm%s  %-5s  %-12s\033[0m %s\n", color, t, m, who, msg; fflush()
    }
    BEGIN { col["api"] = "32"; col["generator"] = "36"; col["redis"] = "31"; col["haproxy"] = "33"
            col["guard"] = "35"; col["tunnel"] = "34" }
    { sub(/\r$/, "") }
    !all && /GET \/health|GET \/whoami|\/lb-health|statistics\/<STATS>|GET \/metrics/ { next }
    $1 == "LOG" {                          # LOG <svc> <time> <task>@<node> | <message>
      split($4, a, "@"); n = split(a[1], p, "."); name = p[1]
      sub(/^market_/, "", name); if (p[2] ~ /^[1-9][0-9]*$/) name = name "." p[2]   # api.3; global services show .0
      i = index($0, " | "); msg = i ? substr($0, i + 3) : ""
      out(col[$2] ? col[$2] : "0", substr($3, 12, 8), host(a[2]), name, msg); next
    }
    $1 == "EVT" {                          # EVT <time> <type> <action> <name>
      out("1;37", substr($2, 12, 8), "SWARM", $3, $4 " " $5); next
    }
    $1 == "JRN" {                          # JRN <machine> <time> <host> dockerd[pid]: ... msg="..."
      m = $0; if (match(m, /msg="[^"]*"/)) m = substr(m, RSTART + 5, RLENGTH - 6)
      else { sub(/^([^ ]+ ){5}/, "", m) }
      out("1;91", substr($3, 12, 8), $2, "docker", m); next
    }
    NF { out("2", "--:--:--", "", "", $0) }   # anything else (an ssh error, say): shown dimmed
  '
}

pick_manager() {
  for vm in mumbai hyderabad micro; do
    if "$SSH" -o ConnectTimeout=6 -o BatchMode=yes -o LogLevel=ERROR -i "${KEY[$vm]}" "${HOST[$vm]}" \
         'sudo docker node ls -q >/dev/null 2>&1'; then echo "$vm"; return 0; fi
  done
  return 1
}

MGR=$(pick_manager) || { echo "No Swarm manager answered (Mumbai, Hyderabad, micro VM)." >&2; exit 1; }
if [ -n "$SINCE" ]; then LOGOPT="--since $SINCE"; JOPT="--since -$SINCE"; else LOGOPT="--tail 0"; JOPT="-n 0"; fi

APP_SCRIPT="trap 'kill 0' EXIT HUP INT TERM
for s in $SERVICES; do
  sudo docker service logs -f -t $LOGOPT market_\$s 2>&1 | sed -u \"s/^/LOG \$s /\" &
done"
if [ "$SWARM" = 1 ]; then
  APP_SCRIPT="$APP_SCRIPT
sudo docker events --filter scope=swarm $( [ -n "$SINCE" ] && echo "--since $SINCE" ) \\
  --format '{{.Time}} {{.Type}} {{.Action}} {{index .Actor.Attributes \"name\"}}' |
  while read -r t rest; do echo \"EVT \$(date -u -d @\$t +%FT%T) \$rest\"; done &"
fi
APP_SCRIPT="$APP_SCRIPT
wait"

JRN_SCRIPT="trap 'kill 0' EXIT HUP INT TERM
sudo env TZ=UTC journalctl -u docker -f $JOPT -o short-iso |
  grep --line-buffered -iE 'became leader|lost leader|elected leader|leader changed|heartbeat fail|node .*(down|unreachable)|failed to send|raft.*(term|campaign)' |
  sed -u 's/^/JRN @TAG@ /'
wait"

printf '\033[1mLive logs from all three machines\033[0m  (services: %s; read through %s; times UTC; Ctrl+C stops)\n' \
  "$(echo $SERVICES | tr ' ' ',')" "${TAG[$MGR]}"
[ "$ALL" = 1 ] || printf '\033[2mHealth checks and stats polls hidden; add --all to see them.\033[0m\n'

# Stopping ends every process this script started, and nothing else. Closing an ssh is enough:
# the remote side then gets a hang-up and stops its own readers. On Windows, ssh.exe is a native
# program that a Git Bash signal doesn't reach, so it is ended through its Windows process id.
descendants() {   # all processes below $1, children before parents
  ps -ef | awk -v root="$1" 'NR > 1 { kids[$3] = kids[$3] " " $2 }
    function walk(p,   n, k, i) { n = split(kids[p], k, " "); for (i = 1; i <= n; i++) { walk(k[i]); print k[i] } }
    END { walk(root) }'
}
stop() {
  trap - EXIT INT TERM
  exec 2>/dev/null   # no "Terminated" notice per reader
  local procs; procs=$(descendants $$)
  for p in $procs; do
    w=$(cat "/proc/$p/winpid" 2>/dev/null) && taskkill //F //PID "$w" >/dev/null 2>&1
    kill -TERM "$p" 2>/dev/null
  done
  exit 0
}
trap stop EXIT INT TERM
remote "$MGR" "$APP_SCRIPT" 2>&1 | fmt &
if [ "$SWARM" = 1 ]; then
  for vm in mumbai hyderabad micro; do
    remote "$vm" "${JRN_SCRIPT//@TAG@/${TAG[$vm]}}" 2>&1 | fmt &
  done
fi
wait
