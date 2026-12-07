import json
import logging
import time

import boto3
from botocore.exceptions import ClientError

from projection.failure import ensure_table
from projection.failure import lambda_handler as failure_handler
from projection.handler import lambda_handler
from projection.handler import targets
from projection.settings import (
    ACCESS_KEY,
    BATCH_LIMIT,
    BATCH_RETRIES,
    CHECKPOINT_PATH,
    ENDPOINT,
    REGION,
    SECRET_KEY,
)

log = logging.getLogger("projection")
AGGREGATES = ("game_aggregate", "user_aggregate")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dynamodb = client("dynamodb")
    stream_client = client("dynamodbstreams")
    ensure_table(dynamodb)
    ensure_config(dynamodb)
    arns = [enable_stream(dynamodb, name) for name in AGGREGATES]
    targets.connect()
    checkpoints = load_checkpoints()
    state = {}
    finished = set()
    log.info("projection listening on %s", ", ".join(arns))
    while True:
        try:
            progress = pump(stream_client, arns, checkpoints, state, finished)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            message = error.response["Error"].get("Message", "")
            if code == "ResourceNotFoundException" or "not found" in message.lower():
                fresh = [enable_stream(dynamodb, name) for name in AGGREGATES]
                if fresh != arns:
                    arns[:] = fresh
                    state.clear()
                    finished.clear()
                    log.info("projection listening on %s", ", ".join(arns))
            else:
                log.warning("stream read failed: %s", message or error)
            time.sleep(1)
            continue
        if not progress:
            time.sleep(1)


def pump(stream_client, arns, checkpoints, state, finished):
    discover(stream_client, arns, checkpoints, state, finished)
    progress = False
    for key, iterator in list(state.items()):
        if not iterator:
            continue
        arn, shard_id = key
        try:
            page = stream_client.get_records(ShardIterator=iterator, Limit=BATCH_LIMIT)
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code in {"ExpiredIteratorException", "TrimmedDataAccessException"}:
                state[key] = open_iterator(stream_client, arn, shard_id, checkpoints.get(checkpoint_key(arn, shard_id)))
                continue
            raise
        records = page.get("Records") or []
        for record in records:
            record["eventSourceARN"] = arn
        if records:
            try:
                deliver(arn, shard_id, records)
            except Exception:
                log.exception("batch failed for %s", shard_id)
                state[key] = open_iterator(
                    stream_client, arn, shard_id, checkpoints.get(checkpoint_key(arn, shard_id))
                )
                continue
            checkpoints[checkpoint_key(arn, shard_id)] = records[-1]["dynamodb"]["SequenceNumber"]
            save_checkpoints(checkpoints)
            progress = True
            log.info("applied %s records from %s", len(records), shard_id)
        nxt = page.get("NextShardIterator")
        if not nxt:
            finished.add(key)
            state.pop(key, None)
            log.info("shard closed %s", shard_id)
        else:
            state[key] = nxt
    return progress


def discover(stream_client, arns, checkpoints, state, finished):
    for arn in arns:
        shards = list_shards(stream_client, arn)
        known = {shard["ShardId"] for shard in shards}
        for shard in shards:
            shard_id = shard["ShardId"]
            key = (arn, shard_id)
            if key in state or key in finished:
                continue
            parent = shard.get("ParentShardId")
            if parent and (arn, parent) not in finished and parent in known:
                continue
            state[key] = open_iterator(stream_client, arn, shard_id, checkpoints.get(checkpoint_key(arn, shard_id)))


def deliver(arn, shard_id, records):
    event = {"Records": records}
    error = None
    result = None
    for attempt in range(BATCH_RETRIES):
        try:
            result = lambda_handler(event, None)
            error = None
            break
        except Exception as exc:
            error = exc
            log.warning("batch retry %s for %s: %s", attempt + 1, shard_id, exc)
            time.sleep(0.2 * (attempt + 1))
    if error is not None:
        failure_handler(failure_event(arn, shard_id, records, str(error)), None)
        return
    failed_ids = {item["itemIdentifier"] for item in result.get("batchItemFailures") or []}
    if not failed_ids:
        return
    failed = [record for record in records if record["dynamodb"]["SequenceNumber"] in failed_ids]
    failure_handler(failure_event(arn, shard_id, failed, "RetryAttemptsExhausted"), None)


def failure_event(arn, shard_id, records, reason):
    sequences = [record["dynamodb"]["SequenceNumber"] for record in records]
    return {
        "version": "1.0",
        "requestContext": {"condition": reason, "functionArn": "local:projection"},
        "DDBStreamBatchInfo": {
            "shardId": shard_id,
            "startSequenceNumber": sequences[0],
            "endSequenceNumber": sequences[-1],
            "streamArn": arn,
            "batchSize": len(records),
            "sequenceNumbers": sequences,
        },
    }


def open_iterator(stream_client, arn, shard_id, sequence):
    params = {"StreamArn": arn, "ShardId": shard_id}
    if sequence:
        params["ShardIteratorType"] = "AFTER_SEQUENCE_NUMBER"
        params["SequenceNumber"] = sequence
    else:
        params["ShardIteratorType"] = "TRIM_HORIZON"
    return stream_client.get_shard_iterator(**params)["ShardIterator"]


def list_shards(stream_client, arn):
    shards = []
    start = None
    while True:
        params = {"StreamArn": arn}
        if start:
            params["ExclusiveStartShardId"] = start
        page = stream_client.describe_stream(**params)["StreamDescription"]
        shards.extend(page.get("Shards") or [])
        start = page.get("LastEvaluatedShardId")
        if not start:
            return shards


def enable_stream(dynamodb, name):
    streams = client("dynamodbstreams")
    for _ in range(40):
        table = dynamodb.describe_table(TableName=name)["Table"]
        spec = table.get("StreamSpecification") or {}
        arn = table.get("LatestStreamArn")
        if table.get("TableStatus") != "ACTIVE":
            time.sleep(0.25)
            continue
        if spec.get("StreamEnabled") and spec.get("StreamViewType") == "NEW_IMAGE" and arn and stream_exists(streams, arn):
            return arn
        if spec.get("StreamEnabled") and arn and not stream_exists(streams, arn):
            reset_local_stream(dynamodb, name)
        elif spec.get("StreamEnabled"):
            dynamodb.update_table(TableName=name, StreamSpecification={"StreamEnabled": False})
        else:
            dynamodb.update_table(
                TableName=name,
                StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
            )
        time.sleep(0.5)
    raise RuntimeError(f"stream on {name} did not become active")


def reset_local_stream(dynamodb, name):
    kinesis = client("kinesis")
    try:
        kinesis.delete_stream(StreamName=f"__ddb_stream_{name}", EnforceConsumerDeletion=True)
    except ClientError:
        pass
    time.sleep(0.5)
    try:
        dynamodb.update_table(TableName=name, StreamSpecification={"StreamEnabled": False})
    except ClientError:
        pass
    time.sleep(0.5)
    dynamodb.update_table(
        TableName=name,
        StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
    )


def stream_exists(streams, arn):
    try:
        streams.describe_stream(StreamArn=arn, Limit=1)
        return True
    except ClientError as error:
        if error.response["Error"]["Code"] == "ResourceNotFoundException":
            return False
        raise


def ensure_config(dynamodb):
    try:
        dynamodb.create_table(
            TableName="projection_config",
            AttributeDefinitions=[{"AttributeName": "board_key", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "board_key", "KeyType": "HASH"}],
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    else:
        dynamodb.get_waiter("table_exists").wait(TableName="projection_config")


def checkpoint_key(arn, shard_id):
    return f"{arn}|{shard_id}"


def load_checkpoints():
    if not CHECKPOINT_PATH.exists():
        return {}
    return json.loads(CHECKPOINT_PATH.read_text(encoding="utf-8"))


def save_checkpoints(checkpoints):
    CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    CHECKPOINT_PATH.write_text(json.dumps(checkpoints, indent=2), encoding="utf-8")


def client(service):
    return boto3.client(
        service,
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=ACCESS_KEY,
        aws_secret_access_key=SECRET_KEY,
    )
