# Shared by scripts/release.sh and scripts/deploy.sh (sourced; needs the mumbai/micro ssh helpers
# or defines micro() itself).
[ "$(type -t micro)" = function ] || micro() { "${SSH:-ssh}" -o ConnectTimeout=10 -i "$MICRO_KEY" "$MICRO_HOST" "$@" 2> >(grep -v -i 'post-quantum\|store now\|upgraded\|openssh.com/pq' >&2); }

# host:port of the 3rd order journal (micro-lb-2's NetBird address). Prints it; fails with advice if
# the journal is not set up yet.
journal_micro_addr() {
  local addr port=${JOURNAL_MICRO_PORT:-16379}
  if [ -n "${JOURNAL_MICRO_ADDR:-}" ]; then echo "$JOURNAL_MICRO_ADDR"; return 0; fi
  addr=$(mumbai "sudo docker node ls --format '{{.ID}} {{.Availability}}' | awk '\$2==\"Drain\" {print \$1}' | head -1 | xargs -r sudo docker node inspect --format '{{.Status.Addr}}'")
  if [ -z "$addr" ]; then echo "Could not find micro-lb-2 (the drained manager) in the Swarm." >&2; return 1; fi
  if ! mumbai "sudo docker secret ls --format '{{.Name}}' | grep -qx journal_password" \
     || ! micro "sudo docker ps --format '{{.Names}}' | grep -qx market_journal_micro"; then
    echo "The order journal on micro-lb-2 is not set up yet. Run: scripts/journal-micro.sh" >&2
    return 1
  fi
  echo "$addr:$port"
}

# Services of older versions that the stack file no longer has. "docker stack deploy" never removes
# a service by itself. Before v1.6 the stack had ONE Redis and ONE generator (market_redis,
# market_generator); they are removed only once every API runs a version that listens to the per-VM
# feeds (REDIS_URLS), so no API is left without prices.
retire_old_services() {
  local old
  old=$(mumbai "sudo docker service ls --format '{{.Name}}' | grep -xE 'market_redis|market_generator' | tr '\n' ' '")
  [ -n "${old// /}" ] || return 0
  if ! mumbai "sudo docker service inspect market_api --format '{{range .Spec.TaskTemplate.ContainerSpec.Env}}{{println .}}{{end}}' | grep -q '^REDIS_URLS='"; then
    echo "     keeping $old: the APIs don't use the per-VM feeds yet"; return 0
  fi
  echo "     waiting until all APIs run the new version before removing $old"
  for _ in $(seq 1 60); do
    if mumbai "img=\$(sudo docker service inspect market_api --format '{{.Spec.TaskTemplate.ContainerSpec.Image}}' | sed 's/@.*//'); \
               want=\$(sudo docker service inspect market_api --format '{{.Spec.Mode.Replicated.Replicas}}'); \
               have=\$(sudo docker service ps market_api --filter desired-state=running --format '{{.Image}} {{.CurrentState}}' | grep -c \"^\$img Running\"); \
               [ \"\$have\" -ge \"\$want\" ]"; then
      mumbai "sudo docker service rm $old >/dev/null" && echo "     removed the old single feed: $old"
      return 0
    fi
    sleep 5
  done
  echo "     the APIs did not finish updating within 5 minutes; $old kept. Remove it later with:" >&2
  echo "       sudo docker service rm $old" >&2
}
