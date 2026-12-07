import time
from decimal import Decimal

import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

from score_service.settings import ACCESS_KEY, ENDPOINT, REGION, SECRET_KEY

serializer = TypeSerializer()
deserializer = TypeDeserializer()


def python_value(value):
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {key: python_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [python_value(item) for item in value]
    return value


def attr(value):
    return serializer.serialize(value)


def from_item(item):
    if not item:
        return None
    return {key: python_value(deserializer.deserialize(raw)) for key, raw in item.items()}


class Store:
    def __init__(self):
        self.client = boto3.client(
            "dynamodb",
            endpoint_url=ENDPOINT,
            region_name=REGION,
            aws_access_key_id=ACCESS_KEY,
            aws_secret_access_key=SECRET_KEY,
        )

    def ensure_tables(self):
        self._table(
            "game_result",
            hash_key="user_id",
            range_key="sk",
        )
        self._table(
            "game_aggregate",
            hash_key="user_id",
            range_key="sk",
            gsi={
                "IndexName": "StreakWatch",
                "KeySchema": [
                    {"AttributeName": "watch_pk", "KeyType": "HASH"},
                    {"AttributeName": "user_id", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            },
            extra_attributes=["watch_pk"],
        )
        self._table("user_aggregate", hash_key="user_id", range_key="sk")
        self._table("admin_audit", hash_key="user_id", range_key="sk")
        for name in ("game_attempt_data", "stage_score", "game_result", "admin_audit"):
            self._enable_ttl(name)
        for name in ("game_aggregate", "user_aggregate"):
            self._enable_stream(name)

    def get(self, table, key):
        response = self.client.get_item(
            TableName=table,
            Key={name: attr(value) for name, value in key.items()},
            ConsistentRead=True,
        )
        return from_item(response.get("Item"))

    def query(self, table, expression, values, names=None):
        params = {
            "TableName": table,
            "KeyConditionExpression": expression,
            "ExpressionAttributeValues": {token: attr(value) for token, value in values.items()},
            "ConsistentRead": True,
        }
        if names:
            params["ExpressionAttributeNames"] = names
        items = []
        while True:
            response = self.client.query(**params)
            for item in response.get("Items", []):
                items.append(from_item(item))
            token = response.get("LastEvaluatedKey")
            if not token:
                return items
            params["ExclusiveStartKey"] = token

    def transact(self, items):
        try:
            self.client.transact_write_items(TransactItems=items)
            return None
        except ClientError as error:
            code = error.response["Error"]["Code"]
            if code != "TransactionCanceledException":
                raise
            return error.response.get("CancellationReasons") or []

    def _table(self, name, hash_key, range_key=None, gsi=None, extra_attributes=None):
        attributes = [{"AttributeName": hash_key, "AttributeType": "S"}]
        keys = [{"AttributeName": hash_key, "KeyType": "HASH"}]
        if range_key:
            attributes.append({"AttributeName": range_key, "AttributeType": "S"})
            keys.append({"AttributeName": range_key, "KeyType": "RANGE"})
        for attribute in extra_attributes or []:
            attributes.append({"AttributeName": attribute, "AttributeType": "S"})
        params = {
            "TableName": name,
            "KeySchema": keys,
            "AttributeDefinitions": attributes,
            "BillingMode": "PAY_PER_REQUEST",
        }
        if gsi:
            params["GlobalSecondaryIndexes"] = [gsi]
        try:
            self.client.create_table(**params)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceInUseException":
                raise
            return
        waiter = self.client.get_waiter("table_exists")
        waiter.wait(TableName=name)

    def _enable_stream(self, name):
        for _ in range(40):
            table = self.client.describe_table(TableName=name)["Table"]
            spec = table.get("StreamSpecification") or {}
            if table.get("TableStatus") != "ACTIVE":
                time.sleep(0.25)
                continue
            if spec.get("StreamEnabled") and spec.get("StreamViewType") == "NEW_IMAGE" and table.get("LatestStreamArn"):
                return
            self.client.update_table(
                TableName=name,
                StreamSpecification={"StreamEnabled": True, "StreamViewType": "NEW_IMAGE"},
            )
            time.sleep(0.25)
        raise RuntimeError(f"stream on {name} did not become active")

    def _enable_ttl(self, name):
        try:
            self.client.update_time_to_live(
                TableName=name,
                TimeToLiveSpecification={"Enabled": True, "AttributeName": "ttl"},
            )
        except ClientError:
            return


def put(table, item, condition=None, values=None):
    operation = {
        "TableName": table,
        "Item": {key: attr(value) for key, value in item.items() if value is not None},
    }
    if condition:
        operation["ConditionExpression"] = condition
    if values:
        operation["ExpressionAttributeValues"] = {token: attr(value) for token, value in values.items()}
    return {"Put": operation}


def update(table, key, expression, condition, values):
    return {
        "Update": {
            "TableName": table,
            "Key": {name: attr(value) for name, value in key.items()},
            "UpdateExpression": expression,
            "ConditionExpression": condition,
            "ExpressionAttributeValues": {token: attr(value) for token, value in values.items()},
        }
    }


def delete(table, key, condition=None, values=None):
    operation = {
        "TableName": table,
        "Key": {name: attr(value) for name, value in key.items()},
    }
    if condition:
        operation["ConditionExpression"] = condition
    if values:
        operation["ExpressionAttributeValues"] = {token: attr(value) for token, value in values.items()}
    return {"Delete": operation}


def retryable(reasons):
    if not reasons:
        return True
    return all(reason.get("Code") in {"None", "ConditionalCheckFailed", "TransactionConflict"} for reason in reasons)


def failed(reasons, index):
    if not reasons or index >= len(reasons):
        return False
    return reasons[index].get("Code") not in {None, "None"}


class TtlCache:
    def __init__(self, seconds):
        self.seconds = seconds
        self._values = {}

    def get(self, key):
        found = self._values.get(key)
        if not found:
            return None
        expires_at, value = found
        if expires_at < time.monotonic():
            self._values.pop(key, None)
            return None
        return value

    def set(self, key, value):
        self._values[key] = (time.monotonic() + self.seconds, value)
