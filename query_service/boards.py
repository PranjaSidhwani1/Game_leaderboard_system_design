import itertools

from redis import Redis
from redis.cluster import RedisCluster
from redis.connection import Connection, ConnectionPool
from redis.exceptions import RedisError

from query_service.settings import GAME_CLUSTER_ENDPOINT, UNIFIED_PRIMARY_URL, UNIFIED_READER_URLS

PAGE_SCRIPT = """
local start_index = tonumber(ARGV[1])
local stop_index = tonumber(ARGV[2])
local members = redis.call('ZRANGE', KEYS[1], start_index, stop_index)
local total = redis.call('ZCARD', KEYS[1])
local ids = {}
for index, member in ipairs(members) do
  local split_at = string.find(member, '\\0', 1, true)
  if split_at then
    ids[index] = string.sub(member, split_at + 1)
  else
    ids[index] = member
  end
end
local rows = {}
if #ids > 0 then
  rows = redis.call('HMGET', KEYS[2], unpack(ids))
end
return {total, ids, rows}
"""

RANK_SCRIPT = """
local member = redis.call('HGET', KEYS[1], ARGV[1])
if not member then
  return false
end
local rank = redis.call('ZRANK', KEYS[2], member)
if not rank then
  return false
end
return rank
"""


class BoardClients:
    def __init__(self):
        self.primary = Redis.from_url(UNIFIED_PRIMARY_URL, decode_responses=True, socket_timeout=2)
        self.replicas = [
            Redis.from_url(url, decode_responses=True, socket_timeout=2) for url in UNIFIED_READER_URLS
        ]
        self._replica_cycle = itertools.cycle(self.replicas)
        host, port = GAME_CLUSTER_ENDPOINT.split(",")[0].split(":")
        self.cluster = RedisCluster(
            host=host,
            port=int(port),
            decode_responses=True,
            socket_timeout=2,
            require_full_coverage=False,
        )
        self._direct = {}

    def connect(self):
        self.primary.ping()
        for replica in self.replicas:
            replica.ping()
        self.cluster.ping()

    def close(self):
        self.primary.close()
        for replica in self.replicas:
            replica.close()
        for client in self._direct.values():
            client.close()
        self.cluster.close()

    def unified_reader(self):
        return next(self._replica_cycle)

    def unified_writer(self):
        return self.primary

    def game_reader(self, key):
        node = self.cluster.get_node_from_key(key, replica=True)
        return self._node_client(node, replica=True)

    def game_writer(self, key):
        node = self.cluster.get_node_from_key(key, replica=False)
        return self._node_client(node, replica=False)

    def _node_client(self, node, replica):
        found = self._direct.get((node.host, node.port, replica))
        if found:
            return found
        client = Redis(
            connection_pool=ConnectionPool(
                host=node.host,
                port=node.port,
                decode_responses=True,
                socket_timeout=2,
                connection_class=ReplicaConnection if replica else Connection,
            )
        )
        self._direct[(node.host, node.port, replica)] = client
        return client


def read_page(client, rank_key, rows_key, start, stop):
    total, user_ids, rows = client.eval_ro(PAGE_SCRIPT, 2, rank_key, rows_key, start, stop)
    return int(total), list(user_ids or []), list(rows or [])


def read_rank(client, members_key, rank_key, user_id):
    rank = client.eval_ro(RANK_SCRIPT, 2, members_key, rank_key, user_id)
    if rank is False or rank is None:
        return None
    return int(rank) + 1


class ReplicaConnection(Connection):
    def on_connect_check_health(self, check_health=True):
        super().on_connect_check_health(check_health=check_health)
        self.send_command("READONLY")
        if self.read_response() != "OK":
            raise RedisError("cluster replica rejected READONLY")


__all__ = ["BoardClients", "RedisError", "read_page", "read_rank"]
