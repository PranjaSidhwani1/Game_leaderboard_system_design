import json
import re
import time
import unicodedata
from datetime import datetime, timezone

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from projection.settings import ACCESS_KEY, ENDPOINT, ID_PATTERN, MAX_INTEGER, MAX_STREAK, REGION, SECRET_KEY

deserializer = TypeDeserializer()
ID_RE = re.compile(ID_PATTERN)

APPLY_SCRIPT = """
local version_text = ARGV[2]
local score_text = ARGV[3]
if not string.match(version_text, '^%d+$') or not string.match(score_text, '^%d+$') then
  return 'reject'
end
local version = tonumber(version_text)
local score = tonumber(score_text)
local limit = 9007199254740991
if (not version) or (not score) or version > limit or score > limit then
  return 'reject'
end
local current = redis.call('HGET', KEYS[3], ARGV[1])
if current and tonumber(current) >= version then
  return 'stale'
end
local previous = redis.call('HGET', KEYS[2], ARGV[1])
if previous then
  redis.call('ZREM', KEYS[1], previous)
end
redis.call('HSET', KEYS[3], ARGV[1], version_text)
local expire_at = tonumber(ARGV[7])
if expire_at and expire_at > 0 then
  redis.call('EXPIREAT', KEYS[1], expire_at)
  redis.call('EXPIREAT', KEYS[2], expire_at)
  redis.call('EXPIREAT', KEYS[3], expire_at)
  redis.call('EXPIREAT', KEYS[4], expire_at)
end
if ARGV[6] == '1' then
  redis.call('HDEL', KEYS[2], ARGV[1])
  redis.call('HDEL', KEYS[4], ARGV[1])
  return 'ok'
end
redis.call('ZADD', KEYS[1], -score, ARGV[4])
redis.call('HSET', KEYS[2], ARGV[1], ARGV[4])
redis.call('HSET', KEYS[4], ARGV[1], ARGV[5])
return 'ok'
"""


def python_value(value):
    from decimal import Decimal

    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {key: python_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [python_value(item) for item in value]
    return value


def image_to_item(image):
    if not image:
        return None
    return {key: python_value(deserializer.deserialize(raw)) for key, raw in image.items()}


def board_keys(calendar_id, board, generation):
    prefix = f"lb:{{{calendar_id}:{board}}}:g{generation}"
    return (
        f"{prefix}:rank",
        f"{prefix}:members",
        f"{prefix}:versions",
        f"{prefix}:rows",
    )


def table_from_arn(arn):
    marker = ":table/"
    if marker not in arn:
        return ""
    return arn.split(marker, 1)[1].split("/stream/", 1)[0]


class Job:
    def __init__(self, sequence, kind, keys, args):
        self.sequence = sequence
        self.kind = kind
        self.keys = keys
        self.args = args


class Catalog:
    def __init__(self):
        self.client = boto3.client(
            "dynamodb",
            endpoint_url=ENDPOINT,
            region_name=REGION,
            aws_access_key_id=ACCESS_KEY,
            aws_secret_access_key=SECRET_KEY,
        )
        self._generations = {}
        self._expiry = {}

    def generations(self, calendar_id, board):
        cache_key = f"{calendar_id}#{board}"
        found = self._fresh(self._generations, cache_key)
        if found is not None:
            return found
        item = self._get("projection_config", {"board_key": {"S": cache_key}})
        active = str((item or {}).get("active_gen") or "1")
        shadow = str((item or {}).get("shadow_gen") or "")
        gens = [active]
        if shadow and shadow != active:
            gens.append(shadow)
        self._generations[cache_key] = (time.monotonic() + 5, gens)
        return gens

    def expire_at(self, calendar_id):
        found = self._fresh(self._expiry, calendar_id)
        if found is not None:
            return found
        item = self._get("calendar_data", {"calendar_id": {"S": calendar_id}})
        stamp = 0
        raw = (item or {}).get("archive_at")
        if raw:
            stamp = int(datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp())
        self._expiry[calendar_id] = (time.monotonic() + 60, stamp)
        return stamp

    def _get(self, table, key):
        try:
            response = self.client.get_item(TableName=table, Key=key, ConsistentRead=True)
        except ClientError as error:
            if error.response["Error"]["Code"] == "ResourceNotFoundException":
                return None
            raise
        return image_to_item(response.get("Item"))

    def _fresh(self, cache, key):
        found = cache.get(key)
        if not found:
            return None
        expires_at, value = found
        if expires_at < time.monotonic():
            cache.pop(key, None)
            return None
        return value


def jobs_for(record, catalog):
    event_name = record.get("eventName")
    if event_name not in {"INSERT", "MODIFY"}:
        return [], None
    dynamodb = record.get("dynamodb") or {}
    sequence = dynamodb.get("SequenceNumber")
    if not sequence:
        return [], "stream record has no sequence number"
    item = image_to_item(dynamodb.get("NewImage"))
    if not item:
        return [], "stream record has no new image"
    table = table_from_arn(record.get("eventSourceARN") or "")
    try:
        user_id, calendar_id, board = identity(table, item)
        version = required_int(item.get("version"), "version")
        score = required_int(item.get("total_score") or 0, "total_score")
        streak = required_int(item.get("streak_count") or 0, "streak_count")
        if version > MAX_INTEGER or score > MAX_INTEGER or streak > MAX_STREAK:
            raise ValueError("value is outside the redis integer range")
        member = encode_member(user_id, streak, item.get("achievement_at"), item)
        row = json.dumps(
            {
                "user_id": user_id,
                "display_name": item.get("display_name") or "",
                "total_score": score,
                "streak_count": streak,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        drop = "1" if item.get("disqualified") or item.get("removed") else "0"
        expire_at = str(catalog.expire_at(calendar_id))
        args = (user_id, str(version), str(score), member, row, drop, expire_at)
    except ValueError as error:
        return [], str(error)
    jobs = []
    for generation in catalog.generations(calendar_id, board):
        kind = "unified" if board == "unified" else "game"
        jobs.append(Job(sequence, kind, board_keys(calendar_id, board, generation), args))
    return jobs, None


def identity(table, item):
    user_id = str(item.get("user_id") or "")
    sk = str(item.get("sk") or "")
    if not ID_RE.fullmatch(user_id):
        raise ValueError("user_id contains unsupported characters")
    if table == "user_aggregate":
        if not ID_RE.fullmatch(sk):
            raise ValueError("calendar_id contains unsupported characters")
        return user_id, sk, "unified"
    if table == "game_aggregate":
        calendar_id, separator, game_id = sk.partition("#")
        if not separator or not ID_RE.fullmatch(calendar_id) or not ID_RE.fullmatch(game_id):
            raise ValueError("game aggregate key is not calendar_id#game_id")
        return user_id, calendar_id, game_id
    raise ValueError(f"stream table {table or 'unknown'} is not an aggregate")


def required_int(value, label):
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{label} is not an integer")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} is not an integer") from None
    if number < 0:
        raise ValueError(f"{label} is negative")
    return number


def encode_member(user_id, streak, achievement_at, item):
    when = achievement_millis(achievement_at)
    name = item.get("name_sort_key")
    if not name:
        name = unicodedata.normalize("NFKC", str(item.get("display_name") or "")).casefold()
    name_hex = str(name).encode("utf-8").hex()
    return f"{MAX_STREAK - streak:08d}|{when:013d}|{name_hex}\x00{user_id}"


def achievement_millis(value):
    if not value:
        return 9_999_999_999_999
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("achievement_at is not a utc timestamp") from None
    millis = int(parsed.timestamp() * 1000)
    if millis < 0 or millis > 9_999_999_999_999:
        raise ValueError("achievement_at is outside the member encoding")
    return millis
