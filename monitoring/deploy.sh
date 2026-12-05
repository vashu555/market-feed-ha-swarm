#!/bin/bash
# Deploy (or update) the HA Lab Monitor on the Mumbai VM. Run from the repo root in Git Bash:
#   bash monitoring/deploy.sh
# Needs in scripts/.env (git-ignored): MUMBAI_KEY, MUMBAI_HOST, and MONITOR_DOMAIN (the public name).
#
# What it does on Mumbai, and nothing else:
#   * builds the image ha-monitor:<date> from monitoring/ + scripts/demo/web/monitor.*;
#   * (re)creates two plain containers, outside the market stack:
#       hamon-dockerproxy  on a private network with no internet; holds the Docker socket; GET-only allowlist
#       hamon-app          published on 127.0.0.1:18090 only (never on the public interface)
#     Their state (subscribers, push keys, password hash) is in the Docker volume hamon-state and survives updates;
#   * first time only: adds an nginx site for MONITOR_DOMAIN -> 127.0.0.1:18090 and gets its certificate
#     with certbot, the same way the other subdomains on this VM are set up.
# It never touches the market stack, Docker itself, or any other nginx site.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . scripts/.env; set +a
: "${MONITOR_DOMAIN:?add MONITOR_DOMAIN=<public hostname> to scripts/.env}"
SSH=${SSH_BIN:-/c/Windows/System32/OpenSSH/ssh.exe}
TAG=$(date +%Y%m%d-%H%M%S)
mumbai() { MSYS_NO_PATHCONV=1 "$SSH" -i "$MUMBAI_KEY" -o BatchMode=yes -o ConnectTimeout=15 "$MUMBAI_HOST" "$@"; }

echo "== copying the build files to Mumbai"
tar -c -C monitoring Dockerfile server.py dockerproxy.py -C ../scripts/demo/web monitor.py monitor.html monitor-sw.js \
  | mumbai "rm -rf ~/ha-monitor/build && mkdir -p ~/ha-monitor/build && tar -x -C ~/ha-monitor/build"

echo "== building and starting (tag $TAG)"
mumbai "bash -s -- '$MONITOR_DOMAIN' '$TAG'" < monitoring/remote-install.sh
