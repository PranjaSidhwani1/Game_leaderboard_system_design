import json
import logging
import time
from datetime import datetime, timedelta, timezone

import boto3
from botocore.exceptions import ClientError

from projection.apply import image_to_item
from projection.settings import ACCESS_KEY, ENDPOINT, REGION, SECRET_KEY
from score_service.settings import WATCH_SHARDS
from workers import reconcile, streak

log = logging.getLogger("scheduler")
GROUP = "leaderboard"
QUEUE = "leaderboard-schedules"
ROLE = "arn:aws:iam::000000000000:role/scheduler"
RETRY_SECONDS = 15 * 60
REPAIR_SECONDS = 60 * 60
RATE_JOBS = {
    "retry-failed-projections": (
        "rate(15 minutes)",
        RETRY_SECONDS,
        {"job": "retry_failed", "schedule_name": "retry-failed-projections"},
    ),
    "repair-aggregates": (
        "rate(1 hour)",
        REPAIR_SECONDS,
        {"job": "repair_aggregates", "schedule_name": "repair-aggregates"},
    ),
}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dynamodb = aws("dynamodb")
    sqs = aws("sqs")
    scheduler = aws("scheduler")
    ensure_fire_table(dynamodb)
    queue_url, queue_arn = ensure_queue(sqs)
    ensure_group(scheduler)
    warned = set()
    while True:
        try:
            sync_schedules(scheduler, queue_arn, dynamodb, warned)
            fire_due(dynamodb)
            drain(sqs, queue_url, dynamodb)
        except ClientError as error:
            log.warning("scheduler tick failed: %s", error.response["Error"].get("Message", error))
            time.sleep(5)


def sync_schedules(scheduler, queue_arn, dynamodb, warned):
    occurrences = list(occurrences_from(dynamodb))
    for occurrence in occurrences:
        expression = f"at({occurrence['end_at'].replace('Z', '')})"
        upsert(scheduler, occurrence["name"], expression, json.dumps(streak_payload(occurrence)), queue_arn, warned)
    for name, (expression, _interval, payload) in RATE_JOBS.items():
        upsert(scheduler, name, expression, json.dumps(payload), queue_arn, warned)
    if not getattr(sync_schedules, "logged", False):
        log.info("synced %s occurrence schedules", len(occurrences))
        sync_schedules.logged = True


def fire_due(dynamodb):
    now = datetime.now(timezone.utc)
    for occurrence in occurrences_from(dynamodb):
        if parse_time(occurrence["end_at"]) > now or fired_at(dynamodb, occurrence["name"]):
            continue
        dispatch(streak_payload(occurrence))
        mark_fired(dynamodb, occurrence["name"])
    for name, (_expression, interval, payload) in RATE_JOBS.items():
        previous = fired_at(dynamodb, name)
        if previous and parse_time(previous) + timedelta(seconds=interval) > now:
            continue
        dispatch(payload)
        mark_fired(dynamodb, name)


def drain(sqs, queue_url, dynamodb):
    response = sqs.receive_message(QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=20)
    for message in response.get("Messages") or []:
        payload = json.loads(message["Body"])
        if recently_fired(dynamodb, payload):
            sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
            continue
        dispatch(payload)
        if name:
            mark_fired(dynamodb, name)
        sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])


def recently_fired(dynamodb, payload):
    name = payload.get("schedule_name")
    previous = fired_at(dynamodb, name) if name else None
    if not previous:
        return False
    if payload.get("job") == "streak_reset":
        return True
    interval = RETRY_SECONDS if payload.get("job") == "retry_failed" else REPAIR_SECONDS
    return parse_time(previous) + timedelta(seconds=interval) > datetime.now(timezone.utc)


def dispatch(payload):
    job = payload["job"]
    if job == "streak_reset":
        reset = 0
        for shard in range(WATCH_SHARDS):
            reset += streak.lambda_handler({**payload, "shard": shard}, None)["reset"]
        log.info(
            "streak reset %s %s %s reset=%s",
            payload["calendar_id"],
            payload["game_id"],
            payload["occurrence_id"],
            reset,
        )
        return
    if job == "retry_failed":
        reconcile.retry_failed()
        return
    if job == "repair_aggregates":
        reconcile.repair()
        return
    raise ValueError(f"unknown schedule job {job}")


def occurrences_from(dynamodb):
    start = None
    while True:
        params = {"TableName": "game_calendar"}
        if start:
            params["ExclusiveStartKey"] = start
        page = dynamodb.scan(**params)
        for raw in page.get("Items") or []:
            item = image_to_item(raw)
            calendar_id, _, game_id = str(item["calendar_game_id"]).partition("#")
            occurrence_id = item["occurrence_id"]
            yield {
                "name": schedule_name(calendar_id, game_id, occurrence_id),
                "calendar_id": calendar_id,
                "game_id": game_id,
                "occurrence_id": occurrence_id,
                "sequence_no": int(item["sequence_no"]),
                "end_at": item["end_at"],
            }
        start = page.get("LastEvaluatedKey")
        if not start:
            return


def streak_payload(occurrence):
    return {
        "job": "streak_reset",
        "schedule_name": occurrence["name"],
        "calendar_id": occurrence["calendar_id"],
        "game_id": occurrence["game_id"],
        "occurrence_id": occurrence["occurrence_id"],
        "sequence_no": occurrence["sequence_no"],
    }


def schedule_name(calendar_id, game_id, occurrence_id):
    return f"streak-{calendar_id}-{game_id}-{occurrence_id}"


def upsert(scheduler, name, expression, payload, queue_arn, warned):
    target = {"Arn": queue_arn, "RoleArn": ROLE, "Input": payload}
    params = {
        "Name": name,
        "GroupName": GROUP,
        "ScheduleExpression": expression,
        "ScheduleExpressionTimezone": "UTC",
        "FlexibleTimeWindow": {"Mode": "OFF"},
        "Target": target,
        "ActionAfterCompletion": "NONE",
    }
    try:
        scheduler.create_schedule(**params)
        return
    except ClientError as error:
        code = error.response["Error"]["Code"]
        if code not in {"ConflictException", "ResourceConflictException"}:
            if name not in warned:
                warned.add(name)
                log.warning("schedule %s was not created: %s", name, error.response["Error"].get("Message", error))
            return
    scheduler.update_schedule(**params)


def ensure_group(scheduler):
    try:
        scheduler.create_schedule_group(Name=GROUP)
    except ClientError as error:
        if error.response["Error"]["Code"] not in {"ConflictException", "ResourceConflictException"}:
            raise


def ensure_queue(sqs):
    queue_url = sqs.create_queue(QueueName=QUEUE)["QueueUrl"]
    attributes = sqs.get_queue_attributes(QueueUrl=queue_url, AttributeNames=["QueueArn"])
    return queue_url, attributes["Attributes"]["QueueArn"]


def ensure_fire_table(dynamodb):
    try:
        dynamodb.create_table(
            TableName="schedule_fire",
            AttributeDefinitions=[{"AttributeName": "schedule_name", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "schedule_name", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    else:
        dynamodb.get_waiter("table_exists").wait(TableName="schedule_fire")


def fired_at(dynamodb, name):
    response = dynamodb.get_item(
        TableName="schedule_fire",
        Key={"schedule_name": {"S": name}},
        ConsistentRead=True,
    )
    item = image_to_item(response.get("Item"))
    return item.get("fired_at") if item else None


def mark_fired(dynamodb, name):
    dynamodb.put_item(
        TableName="schedule_fire",
        Item={
            "schedule_name": {"S": name},
            "fired_at": {"S": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")},
        },
    )


def parse_time(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def aws(service):
    return boto3.client(
        service,
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
    )
