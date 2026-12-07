"""Create local source tables and insert mock rows.

Uses LocalStack DynamoDB only. Does not create aggregate, snapshot,
projection, or leaderboard tables.
"""

import os
import time

import boto3
from botocore.exceptions import ClientError

ENDPOINT = os.environ.get("AWS_ENDPOINT_URL", "http://localhost:4566")
REGION = os.environ.get("AWS_DEFAULT_REGION", "ap-south-1")

CALENDAR_ID = "cal-dec-2026"
TRIVIA = "trivia-rush"
WORD = "word-dash"


def client():
    return boto3.client(
        "dynamodb",
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
    )


def wait_for_localstack(dynamodb):
    for _ in range(40):
        try:
            dynamodb.list_tables()
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError(f"LocalStack DynamoDB is not reachable at {ENDPOINT}")


def ensure_table(dynamodb, name, key_schema, attributes):
    try:
        dynamodb.create_table(
            TableName=name,
            KeySchema=key_schema,
            AttributeDefinitions=attributes,
            BillingMode="PAY_PER_REQUEST",
        )
    except ClientError as error:
        if error.response["Error"]["Code"] != "ResourceInUseException":
            raise
    waiter = dynamodb.get_waiter("table_exists")
    waiter.wait(TableName=name)


def put_items(table, items):
    with table.batch_writer() as batch:
        for item in items:
            batch.put_item(Item=item)


def seed():
    dynamodb = client()
    wait_for_localstack(dynamodb)
    resource = boto3.resource(
        "dynamodb",
        endpoint_url=ENDPOINT,
        region_name=REGION,
        aws_access_key_id=os.environ.get("AWS_ACCESS_KEY_ID", "test"),
        aws_secret_access_key=os.environ.get("AWS_SECRET_ACCESS_KEY", "test"),
    )

    ensure_table(
        dynamodb,
        "user_data",
        [{"AttributeName": "user_id", "KeyType": "HASH"}],
        [{"AttributeName": "user_id", "AttributeType": "S"}],
    )
    ensure_table(
        dynamodb,
        "calendar_data",
        [{"AttributeName": "calendar_id", "KeyType": "HASH"}],
        [{"AttributeName": "calendar_id", "AttributeType": "S"}],
    )
    ensure_table(
        dynamodb,
        "game_configuration",
        [
            {"AttributeName": "calendar_id", "KeyType": "HASH"},
            {"AttributeName": "game_id", "KeyType": "RANGE"},
        ],
        [
            {"AttributeName": "calendar_id", "AttributeType": "S"},
            {"AttributeName": "game_id", "AttributeType": "S"},
        ],
    )
    ensure_table(
        dynamodb,
        "game_calendar",
        [
            {"AttributeName": "calendar_game_id", "KeyType": "HASH"},
            {"AttributeName": "sequence_no", "KeyType": "RANGE"},
        ],
        [
            {"AttributeName": "calendar_game_id", "AttributeType": "S"},
            {"AttributeName": "sequence_no", "AttributeType": "S"},
        ],
    )
    ensure_table(
        dynamodb,
        "game_attempt_data",
        [
            {"AttributeName": "user_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        [
            {"AttributeName": "user_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
    )
    ensure_table(
        dynamodb,
        "stage_score",
        [
            {"AttributeName": "user_id", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        [
            {"AttributeName": "user_id", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
    )

    put_items(
        resource.Table("user_data"),
        [
            {"user_id": "user-aarav", "display_name": "Aarav Shah"},
            {"user_id": "user-meera", "display_name": "Meera Iyer"},
            {"user_id": "user-kabir", "display_name": "Kabir Das"},
            {"user_id": "user-zia", "display_name": "Zia Khan"},
        ],
    )
    put_items(
        resource.Table("calendar_data"),
        [
            {
                "calendar_id": CALENDAR_ID,
                "timezone": "Asia/Kolkata",
                "start_at": "2026-11-30T18:30:00Z",
                "end_at": "2026-12-31T18:29:59Z",
                "archive_at": "2027-03-31T18:30:00Z",
            }
        ],
    )
    put_items(
        resource.Table("game_configuration"),
        [
            {
                "calendar_id": CALENDAR_ID,
                "game_id": TRIVIA,
                "name": "Trivia Rush",
                "max_score": 1000,
                "stage_max": {"q1": 400, "q2": 400, "q3": 200},
                "required_stage_ids": ["q1", "q2", "q3"],
                "weight": 1,
                "counts_toward_unified": True,
                "max_attempt_duration_sec": 7200,
            },
            {
                "calendar_id": CALENDAR_ID,
                "game_id": WORD,
                "name": "Word Dash",
                "max_score": 500,
                "stage_max": {"round1": 300, "round2": 200},
                "required_stage_ids": ["round1", "round2"],
                "weight": 2,
                "counts_toward_unified": True,
                "max_attempt_duration_sec": 28800,
            },
        ],
    )

    trivia_key = f"{CALENDAR_ID}#{TRIVIA}"
    word_key = f"{CALENDAR_ID}#{WORD}"
    put_items(
        resource.Table("game_calendar"),
        [
            occurrence(trivia_key, "000001", "occ-trivia-000001", "2026-12-01T12:30:00Z", "2026-12-01T17:30:00Z"),
            occurrence(trivia_key, "000002", "occ-trivia-000002", "2026-12-03T12:30:00Z", "2026-12-03T17:30:00Z"),
            occurrence(trivia_key, "000003", "occ-trivia-000003", "2026-12-08T12:30:00Z", "2026-12-08T17:30:00Z"),
            occurrence(word_key, "000001", "occ-word-000001", "2026-12-02T06:30:00Z", "2026-12-02T14:30:00Z"),
            occurrence(word_key, "000002", "occ-word-000002", "2026-12-04T06:30:00Z", "2026-12-04T14:30:00Z"),
            occurrence(word_key, "000003", "occ-word-000003", "2026-12-07T06:30:00Z", "2026-12-07T14:30:00Z"),
        ],
    )

    attempts = []
    stages = []

    attempts.append(
        attempt(
            "user-aarav",
            TRIVIA,
            "occ-trivia-000001",
            "att-aarav-trivia-1",
            1,
            "COMPLETED",
            "2026-12-01T13:00:00Z",
            "2026-12-01T15:00:00Z",
            4,
        )
    )
    stages.extend(
        [
            stage("user-aarav", "att-aarav-trivia-1", "q1", 400, "2026-12-01T13:10:00Z"),
            stage("user-aarav", "att-aarav-trivia-1", "q2", 320, "2026-12-01T13:25:00Z"),
            stage("user-aarav", "att-aarav-trivia-1", "q3", 180, "2026-12-01T13:40:00Z"),
        ]
    )

    attempts.append(
        attempt(
            "user-aarav",
            TRIVIA,
            "occ-trivia-000002",
            "att-aarav-trivia-2",
            2,
            "EXPIRED",
            "2026-12-03T14:05:00Z",
            "2026-12-03T16:05:00Z",
            3,
        )
    )
    stages.extend(
        [
            stage("user-aarav", "att-aarav-trivia-2", "q1", 280, "2026-12-03T14:15:00Z"),
            stage("user-aarav", "att-aarav-trivia-2", "q2", 400, "2026-12-03T14:30:00Z"),
        ]
    )

    attempts.append(
        attempt(
            "user-meera",
            WORD,
            "occ-word-000001",
            "att-meera-word-1",
            1,
            "COMPLETED",
            "2026-12-02T07:00:00Z",
            "2026-12-02T15:00:00Z",
            3,
        )
    )
    stages.extend(
        [
            stage("user-meera", "att-meera-word-1", "round1", 300, "2026-12-02T07:20:00Z"),
            stage("user-meera", "att-meera-word-1", "round2", 150, "2026-12-02T07:45:00Z"),
        ]
    )

    attempts.append(
        attempt(
            "user-kabir",
            TRIVIA,
            "occ-trivia-000001",
            "att-kabir-trivia-1",
            1,
            "EXPIRED",
            "2026-12-01T16:00:00Z",
            "2026-12-01T18:00:00Z",
            2,
        )
    )
    stages.append(stage("user-kabir", "att-kabir-trivia-1", "q1", 200, "2026-12-01T16:20:00Z"))

    attempts.append(
        attempt(
            "user-zia",
            WORD,
            "occ-word-000003",
            "att-zia-word-3",
            3,
            "IN_PROGRESS",
            "2026-12-07T13:00:00Z",
            "2026-12-07T21:00:00Z",
            2,
        )
    )
    attempts.append(open_marker("user-zia", WORD, "occ-word-000003", "att-zia-word-3"))
    stages.append(stage("user-zia", "att-zia-word-3", "round1", 240, "2026-12-07T13:20:00Z"))

    put_items(resource.Table("game_attempt_data"), attempts)
    put_items(resource.Table("stage_score"), stages)

    print(f"Seeded LocalStack DynamoDB at {ENDPOINT}")
    for name in (
        "user_data",
        "calendar_data",
        "game_configuration",
        "game_calendar",
        "game_attempt_data",
        "stage_score",
    ):
        count = dynamodb.scan(TableName=name, Select="COUNT")["Count"]
        print(f"  {name}: {count}")


def occurrence(calendar_game_id, sequence_no, occurrence_id, start_at, end_at):
    return {
        "calendar_game_id": calendar_game_id,
        "sequence_no": sequence_no,
        "occurrence_id": occurrence_id,
        "start_at": start_at,
        "end_at": end_at,
    }


def attempt(user_id, game_id, occurrence_id, attempt_id, sequence_no, status, started_at, expires_at, version):
    return {
        "user_id": user_id,
        "sk": f"ATTEMPT#{CALENDAR_ID}#{game_id}#{occurrence_id}#{attempt_id}",
        "attempt_id": attempt_id,
        "calendar_id": CALENDAR_ID,
        "game_id": game_id,
        "occurrence_id": occurrence_id,
        "sequence_no": sequence_no,
        "status": status,
        "started_at": started_at,
        "expires_at": expires_at,
        "version": version,
    }


def open_marker(user_id, game_id, occurrence_id, attempt_id):
    return {
        "user_id": user_id,
        "sk": f"OPEN#{CALENDAR_ID}#{game_id}#{occurrence_id}",
        "attempt_id": attempt_id,
        "calendar_id": CALENDAR_ID,
        "game_id": game_id,
        "occurrence_id": occurrence_id,
        "status": "IN_PROGRESS",
    }


def stage(user_id, attempt_id, stage_id, score, submitted_at):
    return {
        "user_id": user_id,
        "sk": f"{attempt_id}#{stage_id}",
        "attempt_id": attempt_id,
        "stage_id": stage_id,
        "score": score,
        "submitted_at": submitted_at,
    }


if __name__ == "__main__":
    seed()
