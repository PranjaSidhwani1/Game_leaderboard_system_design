from score_service.ddb import Store, update
from score_service.settings import WATCH_SHARDS

store = Store()


def lambda_handler(event, context):
    calendar_id = event["calendar_id"]
    game_id = event["game_id"]
    occurrence_id = event["occurrence_id"]
    sequence_no = int(event["sequence_no"])
    shard = int(event["shard"])
    if shard < 0 or shard >= WATCH_SHARDS:
        raise ValueError("streak shard is outside 0..63")
    watch_pk = f"{calendar_id}#{game_id}#{sequence_no:06d}#{shard}"
    reset = 0
    skipped = 0
    for user_id in watch_users(watch_pk):
        outcome = reset_user(user_id, calendar_id, game_id, occurrence_id, sequence_no)
        if outcome == "reset":
            reset += 1
        else:
            skipped += 1
    return {"shard": shard, "reset": reset, "skipped": skipped}


def watch_users(watch_pk):
    users = []
    start = None
    while True:
        params = {
            "TableName": "game_aggregate",
            "IndexName": "StreakWatch",
            "KeyConditionExpression": "watch_pk = :watch",
            "ExpressionAttributeValues": {":watch": {"S": watch_pk}},
        }
        if start:
            params["ExclusiveStartKey"] = start
        page = store.client.query(**params)
        for item in page.get("Items") or []:
            users.append(item["user_id"]["S"])
        start = page.get("LastEvaluatedKey")
        if not start:
            return users


def reset_user(user_id, calendar_id, game_id, occurrence_id, sequence_no):
    for _ in range(3):
        game_row = store.get("game_aggregate", {"user_id": user_id, "sk": f"{calendar_id}#{game_id}"})
        if not game_row:
            return "skipped"
        if not missed(game_row, occurrence_id, sequence_no):
            return "skipped"
        user_row = None
        if counts_toward_unified(calendar_id, game_id):
            user_row = store.get("user_aggregate", {"user_id": user_id, "sk": calendar_id})
        reasons = store.transact(reset_transaction(game_row, user_row, occurrence_id, sequence_no))
        if reasons is None:
            return "reset"
        if any(reason.get("Code") == "TransactionConflict" for reason in reasons):
            continue
        return "skipped"
    return "skipped"


def missed(row, occurrence_id, sequence_no):
    if int(row.get("streak_count") or 0) <= 0:
        return False
    if row.get("last_started_sequence") is None or int(row["last_started_sequence"]) >= sequence_no:
        return False
    credited = row.get("last_credited_occurrence_id")
    return credited != occurrence_id


def reset_transaction(game_row, user_row, occurrence_id, sequence_no):
    items = [
        update(
            "game_aggregate",
            {"user_id": game_row["user_id"], "sk": game_row["sk"]},
            "SET streak_count = :zero, version = :next REMOVE watch_pk",
            "streak_count > :zero AND last_started_sequence < :sequence AND (attribute_not_exists(last_credited_occurrence_id) OR last_credited_occurrence_id <> :occurrence) AND version = :current",
            {
                ":zero": 0,
                ":next": int(game_row["version"]) + 1,
                ":current": int(game_row["version"]),
                ":sequence": sequence_no,
                ":occurrence": occurrence_id,
            },
        )
    ]
    if user_row:
        new_streak = max(0, int(user_row.get("streak_count") or 0) - int(game_row["streak_count"]))
        items.append(
            update(
                "user_aggregate",
                {"user_id": user_row["user_id"], "sk": user_row["sk"]},
                "SET streak_count = :streak, version = :next",
                "version = :current",
                {
                    ":streak": new_streak,
                    ":next": int(user_row["version"]) + 1,
                    ":current": int(user_row["version"]),
                },
            )
        )
    return items


def counts_toward_unified(calendar_id, game_id):
    item = store.get("game_configuration", {"calendar_id": calendar_id, "game_id": game_id})
    return bool(item and item.get("counts_toward_unified"))

