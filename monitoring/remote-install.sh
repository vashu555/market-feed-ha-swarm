#!/bin/bash
# Runs ON the Mumbai VM, fed by monitoring/deploy.sh:  bash -s -- <domain> <tag>
set -euo pipefail
DOMAIN=$1 TAG=$2
[[ $DOMAIN =~ ^[a-z0-9.-]+$ ]] || { echo "bad domain"; exit 2; }
cd ~/ha-monitor/build
sudo docker build -q -t "ha-monitor:$TAG" . >/dev/null
echo "built ha-monitor:$TAG"

sudo docker network inspect hamon-docker >/dev/null 2>&1 || sudo docker network create --internal hamon-docker >/dev/null
sudo docker network inspect hamon >/dev/null 2>&1 || sudo docker network create hamon >/dev/null
sudo docker rm -f hamon-dockerproxy hamon-app >/dev/null 2>&1 || true
LOG=(--log-opt max-size=5m --log-opt max-file=2)
HARDEN=(--read-only --cap-drop ALL --security-opt no-new-privileges --pids-limit 128)

# The gate: the only container with the Docker socket; private network, no published port, no internet.
sudo docker run -d --name hamon-dockerproxy --restart unless-stopped "${LOG[@]}" "${HARDEN[@]}" \
  --network hamon-docker --network-alias dockerproxy --user 0 --memory 96m --cpus 0.25 \
  -v /var/run/docker.sock:/var/run/docker.sock:ro \
  "ha-monitor:$TAG" python /app/dockerproxy.py >/dev/null

# The monitor: localhost-only port for nginx; reaches the gate, NetBird (HAProxy, journal) and the push services.
sudo docker run -d --name hamon-app --restart unless-stopped "${LOG[@]}" "${HARDEN[@]}" \
  --network hamon --tmpfs /tmp:size=16m --memory 256m --cpus 0.5 \
  -p 127.0.0.1:18090:8080 -v hamon-state:/state \
  -e MONITOR_HOST="$DOMAIN" -e MONITOR_VAPID_SUB="https://$DOMAIN" -e DOCKER_API=http://dockerproxy:2375 \
  "ha-monitor:$TAG" >/dev/null
sudo docker network connect hamon-docker hamon-app
echo "containers started"

SITE=/etc/nginx/sites-available/$DOMAIN
if [ ! -e "$SITE" ]; then
  sudo tee "$SITE" >/dev/null <<EOF
# HA Lab Monitor -> container hamon-app on 127.0.0.1:18090 (deployed by monitoring/deploy.sh)
server {
    listen 80;
    listen [::]:80;
    server_name $DOMAIN;
    client_max_body_size 256k;
    location / {
        proxy_pass http://127.0.0.1:18090;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header X-Forwarded-For \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout 60;
    }
}
EOF
  sudo ln -sf "$SITE" "/etc/nginx/sites-enabled/$DOMAIN"
  sudo nginx -t 2>&1 | tail -1
  sudo systemctl reload nginx
  echo "nginx site added; requesting the certificate"
  sudo certbot --nginx -d "$DOMAIN" --non-interactive --redirect 2>&1 | grep -iE "success|congratulations|error|fail" | head -5
  sudo nginx -t 2>&1 | tail -1 && sudo systemctl reload nginx
else
  echo "nginx site already there (left unchanged)"
fi

sleep 4
echo "== check"
sudo docker ps --filter name=hamon- --format '{{.Names}}: {{.Status}}'
sudo docker logs hamon-app 2>&1 | tail -3
code=$(curl -s -o /dev/null -w '%{http_code}' -H "Host: $DOMAIN" http://127.0.0.1:18090/login)
echo "login page via localhost: HTTP $code"
# keep the 3 newest monitor images, remove older ones
sudo docker image ls ha-monitor --format '{{.Tag}}' | sort -r | tail -n +4 | xargs -r -I{} sudo docker image rm -f ha-monitor:{} >/dev/null 2>&1 || true
