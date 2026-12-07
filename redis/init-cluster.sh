#!/bin/sh
set -eu

HOST=host.docker.internal
PORTS="7001 7002 7003 7004 7005 7006"

for port in $PORTS; do
  echo "waiting for ${HOST}:${port}"
  until redis-cli -h "$HOST" -p "$port" ping 2>/dev/null | grep -q PONG; do
    sleep 1
  done
done

INFO=$(redis-cli -h "$HOST" -p 7001 cluster info | tr -d '\r')
if printf '%s\n' "$INFO" | grep -q 'cluster_state:ok'; then
  echo "game redis cluster is already formed"
  exit 0
fi

# First three nodes become primaries. The next three become their replicas.
redis-cli --cluster create \
  "${HOST}:7001" \
  "${HOST}:7002" \
  "${HOST}:7003" \
  "${HOST}:7004" \
  "${HOST}:7005" \
  "${HOST}:7006" \
  --cluster-replicas 1 \
  --cluster-yes

redis-cli -h "$HOST" -p 7001 cluster info
