import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from projection.apply import jobs_for
from projection.failure import dynamodb
from projection.handler import catalog, targets
from projection.settings import FAILURE_SHARDS, REGION
from redis.exceptions import RedisError

log = logging.getLogger("reconcile")
serializer = TypeSerializer()
SEGMENTS = 4


def retry_failed():
    repaired = 0
    kept = 0
    now = datetime.now(timezone.utc)
    for hours_ago in range(4):
        hour = (now - timedelta(hours=hours_ago)).strftime("%Y-%m-%d-%H")
        for shard in range(FAILURE_SHARDS):
            for item in query_hour(f"{hour}#{shard:02d}"):
                if repair_failure(item):
                    repaired += 1
                else:
                    kept += 1
    log.info("failed projection retry repaired=%s kept=%s", repaired, kept)
    return {"repaired": repaired, "kept": kept}


def repair():
    checked = 0
    repaired = 0
    for table in ("game_aggregate", "user_aggregate"):
        for raw in parallel_scan(table):
            checked += 1
            item = {key: serializer_value(raw[key]) for key in raw}
            if "version" not in item or "user_id" not in item:
                continue
            if apply_item(table, item) == "repaired":
                repaired += 1
    log.info("aggregate repair checked=%s repaired=%s", checked, repaired)
    return {"checked": checked, "repaired": repaired}


def repair_failure(failure):
    user_id, board, _version = failure["sk"].split("#", 2)
    table = "user_aggregate" if board == "unified" else "game_aggregate"
    item = load_aggregate(table, user_id, failure.get("calendar_id"), board)
    if not item:
        delete_failure(failure)
        return True
    outcome = apply_item(table, item)
    if outcome in {"current", "repaired"}:
        delete_failure(failure)
        return True
    return False


def apply_item(table, item):
    record = {
        "eventName": "MODIFY",
        "eventSourceARN": f"arn:aws:dynamodb:{REGION}:000000000000:table/{table}/stream/reconcile",
        "dynamodb": {
            "SequenceNumber": str(item.get("version") or 0),
            "NewImage": {key: serializer.serialize(value) for key, value in item.items() if value is not None},
        },
    }
    jobs, error = jobs_for(record, catalog)
    if error or not jobs:
        log.warning("reconcile skipped %s %s: %s", table, item.get("user_id"), error or "no jobs")
        return "rejected"
    try:
        behind = [job for job in jobs if version_behind(job, int(item["version"]))]
        if not behind:
            return "current"
        statuses = targets.apply(behind)
    except RedisError as exc:
        log.warning("reconcile redis unavailable: %s", exc)
        return "unavailable"
    if any(status == "reject" for values in statuses.values() for status in values):
        return "rejected"
    return "repaired"


def version_behind(job, version):
    stored = targets.stored_version(job)
    return stored is None or stored < version


def load_aggregate(table, user_id, calendar_id, board):
    if calendar_id and board == "unified":
        return get_item(table, user_id, calendar_id)
    if calendar_id and board != "unified":
        return get_item(table, user_id, f"{calendar_id}#{board}")
    for item in query_user(table, user_id):
        if board == "unified" or item.get("game_id") == board or str(item.get("sk", "")).endswith(f"#{board}"):
            return item
    return None


def query_hour(pk):
    items = []
    start = None
    while True:
        params = {
            "TableName": "failed_projection",
            "KeyConditionExpression": "pk = :pk",
            "ExpressionAttributeValues": {":pk": {"S": pk}},
        }
        if start:
            params["ExclusiveStartKey"] = start
        try:
            page = dynamodb.query(**params)
        except ClientError as error:
            if error.response["Error"]["Code"] == "ResourceNotFoundException":
                return []
            raise
        items.extend(plain(page.get("Items") or []))
        start = page.get("LastEvaluatedKey")
        if not start:
            return items


def query_user(table, user_id):
    items = []
    start = None
    while True:
        params = {
            "TableName": table,
            "KeyConditionExpression": "user_id = :user",
            "ExpressionAttributeValues": {":user": {"S": user_id}},
        }
        if start:
            params["ExclusiveStartKey"] = start
        page = dynamodb.query(**params)
        items.extend(plain(page.get("Items") or []))
        start = page.get("LastEvaluatedKey")
        if not start:
            return items


def get_item(table, user_id, sk):
    response = dynamodb.get_item(
        TableName=table,
        Key={"user_id": {"S": user_id}, "sk": {"S": sk}},
        ConsistentRead=True,
    )
    item = response.get("Item")
    return plain([item])[0] if item else None


def delete_failure(failure):
    dynamodb.delete_item(
        TableName="failed_projection",
        Key={"pk": {"S": failure["pk"]}, "sk": {"S": failure["sk"]}},
    )


def parallel_scan(table):
    def segment(number):
        found = []
        start = None
        while True:
            params = {"TableName": table, "Segment": number, "TotalSegments": SEGMENTS}
            if start:
                params["ExclusiveStartKey"] = start
            page = dynamodb.scan(**params)
            found.extend(page.get("Items") or [])
            start = page.get("LastEvaluatedKey")
            if not start:
                return found

    rows = []
    with ThreadPoolExecutor(max_workers=SEGMENTS) as pool:
        for part in pool.map(segment, range(SEGMENTS)):
            rows.extend(part)
    return rows


def plain(items):
    from projection.apply import image_to_item

    return [image_to_item(item) for item in items]


def serializer_value(value):
    from projection.apply import python_value

    return python_value(TypeDeserializer().deserialize(value))
