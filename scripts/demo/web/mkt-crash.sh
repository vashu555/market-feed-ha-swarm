#!/bin/bash
# Make THIS VM look crashed to the market lab's Swarm, without stopping Docker.
# Everything else on the VM (website, OpenSearch, n8n, voice services...) keeps running.
#
#   sudo bash mkt-crash.sh crash     cut this VM off from the other Swarm machines + stop its market_* containers
#   sudo bash mkt-crash.sh restore   reconnect it; Swarm restarts its market containers by itself
#   sudo bash mkt-crash.sh status    prints "crashed" or "normal"
#
# How: firewall rules (tagged "mkt-crash") drop traffic between this VM and the OTHER Swarm managers on the
# NetBird interface only (wt0). Only Docker talks to those machines over NetBird, so only the Swarm notices:
# the others stop hearing from this VM, elect a new Leader if needed, and move Redis/the generator.
# Safety net: the rules remove themselves after 15 minutes even if nobody presses "restore".
# Rules are not saved, so a reboot also clears them.
set -u
TAG=mkt-crash
SELF=/var/tmp/mkt-crash.sh
has_rules() { iptables -S | grep -q -- "--comment $TAG"; }
undo_net() {
  while has_rules; do
    rule=$(iptables -S | grep -- "--comment $TAG" | head -1 | sed 's/^-A /-D /')
    iptables $rule || break
  done
}

case "${1:-}" in
crash)
  if has_rules; then echo "This VM is already cut off. Press 'Bring it back' first."; exit 5; fi
  # The other managers' NetBird addresses, as Swarm knows them (read BEFORE cutting the link).
  peers=$(docker node ls --format '{{.Self}} {{.ID}}' 2>/dev/null | awk '$1=="false"{print $2}' \
          | xargs -r docker node inspect --format '{{.Status.Addr}}' 2>/dev/null | grep -E '^100\.' | sort -u)
  [ -n "$peers" ] || { echo "Could not read the other machines' addresses from Swarm. Nothing was changed."; exit 6; }
  for p in $peers; do
    iptables -I INPUT  -i wt0 -s "$p" -m comment --comment $TAG -j DROP
    iptables -I OUTPUT -o wt0 -d "$p" -m comment --comment $TAG -j DROP
  done
  systemd-run --quiet --unit "mkt-crash-undo-$(date +%s)" --on-active=15min /bin/bash "$SELF" restore-net >/dev/null 2>&1
  # Stop this VM's lab containers. For ~10 s this VM may still believe it leads and restart some,
  # so keep stopping for 45 s (in the background, so the button returns at once).
  systemd-run --quiet --unit "mkt-crash-stopper-$(date +%s)" /bin/bash -c \
    'end=$((SECONDS+45)); while [ $SECONDS -lt $end ]; do ids=$(docker ps -q -f name=market_); [ -n "$ids" ] && docker stop -t 3 $ids >/dev/null 2>&1; sleep 2; done' >/dev/null 2>&1
  echo "Cut off from $(echo $peers | tr '\n' ' ')and stopping this VM's lab containers. Docker and everything else keep running. Undoes itself after 15 minutes."
  ;;
restore-net)
  undo_net
  ;;
restore)
  systemctl stop 'mkt-crash-stopper-*' 'mkt-crash-undo-*' >/dev/null 2>&1
  if ! has_rules; then echo "This VM was not cut off. Nothing to do."; exit 0; fi
  undo_net
  echo "Reconnected. Swarm restarts this VM's lab containers by itself (the APIs can take about 35 s)."
  ;;
status)
  if has_rules; then echo crashed; else echo normal; fi
  ;;
*)
  echo "usage: $0 crash|restore|status"; exit 2
  ;;
esac
