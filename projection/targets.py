from redis import Redis
from redis.cluster import RedisCluster
from redis.connection import Connection, ConnectionPool
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoScriptError, ResponseError, TimeoutError as RedisTimeoutError

from projection.apply import APPLY_SCRIPT
from projection.settings import GAME_CLUSTER_ENDPOINT, UNIFIED_PRIMARY_URL


class Targets:
    def __init__(self):
        self.unified = None
        self.cluster = None
        self._nodes = {}
        self._sha = {}

    def connect(self):
        self.unified = Redis.from_url(UNIFIED_PRIMARY_URL, decode_responses=True, socket_timeout=5)
        host, port = GAME_CLUSTER_ENDPOINT.split(",")[0].split(":")
        self.cluster = RedisCluster(
            host=host,
            port=int(port),
            decode_responses=True,
            socket_timeout=5,
            require_full_coverage=False,
        )
        self.unified.ping()
        self.cluster.ping()

    def close(self):
        if self.unified:
            self.unified.close()
        for client in self._nodes.values():
            client.close()
        if self.cluster:
            self.cluster.close()

    def stored_version(self, job):
        if self.unified is None:
            self.connect()
        raw = self._client(job).hget(job.keys[2], job.args[0])
        if raw is None:
            return None
        return int(raw)

    def apply(self, jobs):
        if not jobs:
            return []
        if self.unified is None:
            self.connect()
        groups = {}
        order = []
        for job in jobs:
            client = self._client(job)
            if client not in groups:
                groups[client] = []
                order.append(client)
            groups[client].append(job)
        statuses = {}
        for client in order:
            for job, status in zip(groups[client], self._pipeline(client, groups[client])):
                statuses.setdefault(job.sequence, []).append(status)
        return statuses

    def _client(self, job):
        if job.kind == "unified":
            return self.unified
        node = self.cluster.get_node_from_key(job.keys[0], replica=False)
        found = self._nodes.get((node.host, node.port))
        if found:
            return found
        client = Redis(
            connection_pool=ConnectionPool(
                host=node.host,
                port=node.port,
                decode_responses=True,
                socket_timeout=5,
                connection_class=Connection,
            )
        )
        self._nodes[(node.host, node.port)] = client
        return client

    def _pipeline(self, client, jobs):
        statuses = self._eval(client, jobs)
        if any(status == "noscript" for status in statuses):
            self._sha.pop(id(client), None)
            statuses = self._eval(client, jobs)
        if any(status == "noscript" for status in statuses):
            raise RedisConnectionError("projection script did not load")
        return statuses

    def _eval(self, client, jobs):
        sha = self._sha.get(id(client))
        if not sha:
            sha = client.script_load(APPLY_SCRIPT)
            self._sha[id(client)] = sha
        pipe = client.pipeline(transaction=False)
        for job in jobs:
            pipe.evalsha(sha, 4, *job.keys, *job.args)
        results = pipe.execute(raise_on_error=False)
        statuses = []
        for result in results:
            if isinstance(result, NoScriptError):
                statuses.append("noscript")
                continue
            if isinstance(result, (RedisConnectionError, RedisTimeoutError)):
                raise result
            if isinstance(result, ResponseError):
                statuses.append("reject")
                continue
            statuses.append(result)
        return statuses
