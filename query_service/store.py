import boto3
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError
from decimal import Decimal

from query_service.settings import ACCESS_KEY, ENDPOINT, REGION, SECRET_KEY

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
        self._table("leaderboard_snapshot", "board_key", "page")
        self._table("projection_config", "board_key")

    def get(self, table, key):
        try:
            response = self.client.get_item(
                TableName=table,
                Key={name: attr(value) for name, value in key.items()},
                ConsistentRead=True,
            )
        except ClientError as error:
            if error.response["Error"]["Code"] == "ResourceNotFoundException":
                return None
            raise
        return from_item(response.get("Item"))

    def query_prefix(self, table, user_id, prefix):
        response = self.client.query(
            TableName=table,
            KeyConditionExpression="user_id = :user AND begins_with(sk, :prefix)",
            ExpressionAttributeValues={":user": attr(user_id), ":prefix": attr(prefix)},
            ConsistentRead=True,
        )
        return [from_item(item) for item in response.get("Items", [])]

    def put_snapshot(self, board_key, page, body, etag, generated_at):
        self.client.put_item(
            TableName="leaderboard_snapshot",
            Item={
                "board_key": attr(board_key),
                "page": attr(str(page)),
                "body": attr(body),
                "etag": attr(etag),
                "generated_at": attr(generated_at),
            },
        )

    def _table(self, name, hash_key, range_key=None):
        attributes = [{"AttributeName": hash_key, "AttributeType": "S"}]
        keys = [{"AttributeName": hash_key, "KeyType": "HASH"}]
        if range_key:
            attributes.append({"AttributeName": range_key, "AttributeType": "S"})
            keys.append({"AttributeName": range_key, "KeyType": "RANGE"})
        try:
            self.client.create_table(
                TableName=name,
                AttributeDefinitions=attributes,
                KeySchema=keys,
                BillingMode="PAY_PER_REQUEST",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceInUseException":
                raise
            return
        self.client.get_waiter("table_exists").wait(TableName=name)
