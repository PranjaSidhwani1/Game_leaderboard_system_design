import time
import zlib
from datetime import datetime, timezone

import boto3
from botocore.exceptions import ClientError

from projection.apply import identity, image_to_item, table_from_arn
from projection.settings import (
    ACCESS_KEY,
    ENDPOINT,
    FAILURE_SHARDS,
    FAILURE_TTL_DAYS,
    REGION,
    SECRET_KEY,
)

dynamodb = boto3.client(
    "dynamodb",
    endpoint_url=ENDPOINT,
    region_name=REGION,
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
)
streams = boto3.client(
    "dynamodbstreams",
    endpoint_url=ENDPOINT,
    region_name=REGION,
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
)


def lambda_handler(event, context):
    info = event.get("DDBStreamBatchInfo") or {}
    reason = (event.get("requestContext") or {}).get("condition") or "projection failed"
    wanted = set(info.get("sequenceNumbers") or [])
    for record in records_in(info):
        sequence = (record.get("dynamodb") or {}).get("SequenceNumber")
        if wanted and sequence not in wanted:
            continue
        put_failure(record, reason)
    return {"written": True}


def records_in(info):
    arn = info.get("streamArn")
    start = info.get("startSequenceNumber")
    end = info.get("endSequenceNumber")
    if not arn or not start:
        return []
    iterator = streams.get_shard_iterator(
        StreamArn=arn,
        ShardId=info["shardId"],
        ShardIteratorType="AT_SEQUENCE_NUMBER",
        SequenceNumber=start,
    )["ShardIterator"]
    found = []
    while iterator and len(found) < 1000:
        page = streams.get_records(ShardIterator=iterator, Limit=100)
        for record in page.get("Records") or []:
            record.setdefault("eventSourceARN", arn)
            sequence = (record.get("dynamodb") or {}).get("SequenceNumber")
            if sequence and int(sequence) > int(end or start):
                return found
            if sequence and int(sequence) >= int(start):
                found.append(record)
        iterator = page.get("NextShardIterator")
        if not page.get("Records"):
            break
    return found


def put_failure(record, reason):
    item = image_to_item((record.get("dynamodb") or {}).get("NewImage")) or {}
    table = table_from_arn(record.get("eventSourceARN") or "")
    try:
        user_id, calendar_id, board = identity(table, item)
        version = int(item.get("version") or 0)
    except (ValueError, TypeError):
        user_id = str(item.get("user_id") or "unknown")
        calendar_id = str(item.get("calendar_id") or "")
        board = "unknown"
        version = 0
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H")
    shard = zlib.crc32(user_id.encode("utf-8")) % FAILURE_SHARDS
    item_out = {
        "pk": {"S": f"{hour}#{shard:02d}"},
        "sk": {"S": f"{user_id}#{board}#{version}"},
        "reason": {"S": str(reason)[:500]},
        "ttl": {"N": str(int(time.time()) + FAILURE_TTL_DAYS * 86400)},
    }
    if calendar_id:
        item_out["calendar_id"] = {"S": calendar_id}
    dynamodb.put_item(TableName="failed_projection", Item=item_out)


def ensure_table(client):
    try:
        client.create_table(
            TableName="failed_projection",
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    else:
        client.get_waiter("table_exists").wait(TableName="failed_projection")
    try:
        client.update_time_to_live(
            TableName="failed_projection",
            TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
        )
    except ClientError:
        return
