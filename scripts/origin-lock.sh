#!/bin/bash
# Close HAProxy's published ports (18080 = site, 18404 = stats) to the internet on THIS VM.
# After this, visitors reach the site only through Cloudflare (https://market.<your-domain>).
# Still works: the tunnel connector (it uses localhost:18080) and the Swarm machines talking to
# each other over NetBird (wt0), e.g. the guard and the web panel.
#
#   sudo bash origin-lock.sh install   add the rules now and after every boot / Docker start
#   sudo bash origin-lock.sh remove    take the rules and the boot unit away again
#   sudo bash origin-lock.sh status    show the rules
#
# Why the DOCKER-USER chain: ports published by Docker never reach the normal INPUT firewall;
# Docker sends that traffic through FORWARD, and DOCKER-USER is the spot Docker keeps for your own
# rules there (it never deletes them). --ctorigdstport matches the port the visitor asked for
# (18080) even after Docker has rewritten it to the container's 8080.
# Only the public network card is closed (the one the default route uses), not NetBird or localhost.
set -euo pipefail
PORTS="18080 18404"
TAG=market-origin-lock
DEST=/usr/local/sbin/market-origin-lock.sh
UNIT=/etc/systemd/system/market-origin-lock.service

pubif() { ip route get 1.1.1.1 | awk '{for (i = 1; i < NF; i++) if ($i == "dev") print $(i + 1)}'; }
rule()  { echo "-i $1 -p tcp -m conntrack --ctorigdstport $2 -m comment --comment $TAG -j DROP"; }

apply() {
  local IF; IF=$(pubif)
  [ -n "$IF" ] || { echo "Could not find the public network card."; exit 1; }
  for ipt in iptables ip6tables; do
    $ipt -n -L DOCKER-USER >/dev/null 2>&1 || continue      # Docker not started yet / no IPv6 rules
    for p in $PORTS; do
      # shellcheck disable=SC2046
      $ipt -C DOCKER-USER $(rule "$IF" "$p") 2>/dev/null || $ipt -I DOCKER-USER $(rule "$IF" "$p")
    done
  done
  echo "Closed $PORTS to the internet on $IF (IPv4 + IPv6)."
}

clear_rules() {
  local r
  for ipt in iptables ip6tables; do
    while r=$($ipt -S DOCKER-USER 2>/dev/null | grep -- "--comment $TAG" | head -1) && [ -n "$r" ]; do
      # shellcheck disable=SC2086
      $ipt ${r/-A /-D }
    done
  done
}

case "${1:-}" in
install)
  cp "$0" "$DEST" && chmod 755 "$DEST"
  cat > "$UNIT" <<EOF
[Unit]
Description=Close the market lab's HAProxy ports (${PORTS}) to the internet
After=docker.service
PartOf=docker.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=$DEST apply

[Install]
WantedBy=docker.service
EOF
  systemctl daemon-reload
  systemctl enable --now market-origin-lock.service >/dev/null 2>&1
  apply
  ;;
apply)  apply ;;
remove)
  systemctl disable --now market-origin-lock.service >/dev/null 2>&1 || true
  rm -f "$UNIT" "$DEST"; systemctl daemon-reload
  clear_rules
  echo "Removed: $PORTS are reachable again (if the cloud firewall allows them)."
  ;;
status)
  for ipt in iptables ip6tables; do echo "== $ipt"; $ipt -S DOCKER-USER 2>/dev/null | grep -- "--comment $TAG" || echo "(no rules)"; done
  ;;
*) echo "usage: sudo bash $0 install|remove|status"; exit 2 ;;
esac
