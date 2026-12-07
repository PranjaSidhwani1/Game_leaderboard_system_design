#!/bin/sh
set -eu

ANNOUNCE_IP=$(awk '/host.docker.internal/ {print $1; exit}' /etc/hosts)
if [ -z "$ANNOUNCE_IP" ]; then
  echo "host.docker.internal is missing from /etc/hosts" >&2
  exit 1
fi

exec redis-server \
  --bind 0.0.0.0 \
  --port 6379 \
  --protected-mode no \
  --appendonly yes \
  --maxmemory-policy noeviction \
  --cluster-enabled yes \
  --cluster-config-file /data/nodes.conf \
  --cluster-node-timeout 5000 \
  --cluster-announce-ip "$ANNOUNCE_IP" \
  --cluster-announce-port "$ANNOUNCE_PORT" \
  --cluster-announce-bus-port "$ANNOUNCE_BUS_PORT"
