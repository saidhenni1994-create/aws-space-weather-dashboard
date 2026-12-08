"""CloudWatch telemetry, write-once archives, and a durable alert outbox."""
import hashlib
import json
import logging
import os
import time
from functools import wraps
from uuid import uuid4

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

NAMESPACE = "SpaceWeather"
LOG = logging.getLogger(__name__)
LOG.setLevel(logging.INFO)
LEASE_SECONDS = 120


def monitored(operation):
    def decorate(function):
        @wraps(function)
        def invoke(event, context):
            started = time.monotonic()
            metrics = {"Runs": 1, "Errors": 0}
            try:
                result = function(event, context)
                metrics.update(result)
                return result
            except Exception:
                metrics["Errors"] = 1
                raise
            finally:
                metrics["DurationMs"] = (time.monotonic() - started) * 1000
                LOG.info(json.dumps({"operation": operation, **metrics}))
                try:
                    boto3.client("cloudwatch").put_metric_data(
                        Namespace=NAMESPACE,
                        MetricData=[
                            {"MetricName": name, "Value": value,
                             "Unit": "Milliseconds" if name == "DurationMs" else "Count",
                             "Dimensions": [{"Name": "Operation", "Value": operation}]}
                            for name, value in metrics.items()
                        ],
                    )
                except (BotoCoreError, ClientError):
                    LOG.exception("CloudWatch metrics unavailable")
        return invoke
    return decorate


def archive_observation(item):
    """Archive the first normalized value for each source and timestamp."""
    prefix = "observations" if item["kind"] == "kp" else "observations/solar-wind"
    key = f'{prefix}/{item["source"]}/{item["observed_at"][:10]}/{item["observed_at"]}.json'
    try:
        boto3.client("s3").put_object(
            Bucket=os.environ["ARCHIVE_BUCKET"], Key=key,
            Body=json.dumps(item, default=str, sort_keys=True).encode(),
            ContentType="application/json", ServerSideEncryption="AES256", IfNoneMatch="*",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {"PreconditionFailed", "412"}:
            raise


def persist_observation(table, item):
    """Commit the reading and its alert together using a DynamoDB transaction."""
    entries = [item]
    if item["kind"] == "kp" and item["kp"] >= 5:
        entries.append({
            "kind": "alert", "id": item["id"], "attempts": 0, "due_at": 0,
            "message": f'{item["source"]} Kp {item["kp"]} at {item["observed_at"]}',
        })
    try:
        table.meta.client.transact_write_items(TransactItems=[
            {"Put": {"TableName": table.name, "Item": entry,
                     "ConditionExpression": "attribute_not_exists(id)"}} for entry in entries
        ])
    except ClientError as exc:
        response = exc.response
        reasons = response.get("CancellationReasons", [])
        if (response["Error"]["Code"] == "TransactionCanceledException" and reasons
                and reasons[0].get("Code") == "ConditionalCheckFailed"):
            return False
        raise
    return True


def claim(table, key, now, token):
    try:
        return table.update_item(
            Key=key, ConditionExpression=Attr("due_at").lte(now),
            UpdateExpression="SET due_at = :lease, lease_token = :token ADD attempts :one",
            ExpressionAttributeValues={":lease": now + LEASE_SECONDS, ":token": token, ":one": 1},
            ReturnValues="ALL_NEW",
        )["Attributes"]
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        return None


def deliver(table, sns, key, now):
    token = uuid4().hex
    item = claim(table, key, now, token)
    if item is None:
        return None
    event_id = hashlib.sha256(item["id"].encode()).hexdigest()
    values = {":token": token}
    try:
        sns.publish(
            TopicArn=os.environ["ALERT_TOPIC"],
            Message=json.dumps({"event_id": event_id, "observation_id": item["id"],
                                "message": item["message"]}),
            MessageGroupId="kp-storms", MessageDeduplicationId=event_id,
        )
    except (BotoCoreError, ClientError):
        LOG.exception("Alert publish failed for event %s", event_id)
        values[":retry"] = int(time.time()) + min(900, 60 * 2 ** min(int(item["attempts"]) - 1, 4))
        update = "SET due_at = :retry REMOVE lease_token"
        metric = "AlertPublishFailures"
    else:
        values[":sent"] = int(time.time())
        values[":expiry"] = values[":sent"] + 30 * 86400
        update = "SET sent_at = :sent, expires_at = :expiry REMOVE due_at, lease_token"
        metric = "AlertsPublished"
    table.update_item(
        Key=key, ConditionExpression="lease_token = :token",
        UpdateExpression=update, ExpressionAttributeValues=values,
    )
    return metric


@monitored("Dispatch")
def dispatch(event, context):
    """Process due entries independently of ingestion, including after a crash."""
    table = boto3.resource("dynamodb").Table(os.environ["WEATHER_TABLE"])
    sns = boto3.client("sns")
    now = int(time.time())
    metrics = {"AlertsPublished": 0, "AlertPublishFailures": 0, "DueAlerts": 0}
    query = {
        "KeyConditionExpression": Key("kind").eq("alert"),
        "FilterExpression": Attr("due_at").lte(now),
        "ProjectionExpression": "kind, id",
    }
    while True:
        if context and context.get_remaining_time_in_millis() < 5000:
            return metrics
        page = table.query(**query)
        for item in page["Items"]:
            metrics["DueAlerts"] += 1
            if context and context.get_remaining_time_in_millis() < 5000:
                return metrics
            metric = deliver(table, sns, item, now)
            if metric:
                metrics[metric] += 1
        if "LastEvaluatedKey" not in page:
            return metrics
        query["ExclusiveStartKey"] = page["LastEvaluatedKey"]
