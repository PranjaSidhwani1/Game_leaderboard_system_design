#!/bin/sh
set -eu

for port in 7101 7102 7103 7104 7105 7106; do
  bus=$((port + 10000))
  mkdir -p "/data/${port}"
  redis-server \
    --bind 0.0.0.0 \
    --port "$port" \
    --protected-mode no \
    --dir "/data/${port}" \
    --appendonly yes \
    --maxmemory-policy noeviction \
    --cluster-enabled yes \
    --cluster-config-file nodes.conf \
    --cluster-node-timeout 5000 \
    --cluster-announce-ip 127.0.0.1 \
    --cluster-announce-port "$port" \
    --cluster-announce-bus-port "$bus" \
    --daemonize yes
done

for port in 7101 7102 7103 7104 7105 7106; do
  until redis-cli -p "$port" ping 2>/dev/null | grep -q PONG; do
    sleep 0.2
  done
done

INFO=$(redis-cli -p 7101 cluster info | tr -d '\r')
if ! printf '%s\n' "$INFO" | grep -q 'cluster_state:ok'; then
  redis-cli --cluster create \
    127.0.0.1:7101 \
    127.0.0.1:7102 \
    127.0.0.1:7103 \
    127.0.0.1:7104 \
    127.0.0.1:7105 \
    127.0.0.1:7106 \
    --cluster-replicas 1 \
    --cluster-yes
fi

while true; do
  redis-cli -p 7101 ping | grep -q PONG
  sleep 5
done
