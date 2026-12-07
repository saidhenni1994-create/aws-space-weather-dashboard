"""Normalize fixed public feeds and persist a bounded set of observations."""
import json
import logging
import os
from urllib.parse import urlencode
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.request import urlopen

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

NOAA = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
NASA = "https://api.nasa.gov/DONKI/GST"
logger = logging.getLogger(__name__)


def fetch_json(url):
    with urlopen(url, timeout=8) as response:
        content = response.read(2_000_001)
    if len(content) > 2_000_000:
        raise ValueError("Upstream payload exceeded size limit")
    return json.loads(content)


def normalize(time_text, value, source):
    try:
        when = datetime.fromisoformat(time_text.replace("Z", "+00:00"))
        kp = Decimal(str(value))
        if not kp.is_finite() or not 0 <= kp <= 9:
            raise ValueError("Kp is outside the 0–9 scale")
    except (AttributeError, TypeError, InvalidOperation, ValueError) as exc:
        raise ValueError("Invalid observation") from exc
    when = when.replace(tzinfo=when.tzinfo or timezone.utc).astimezone(timezone.utc)
    timestamp = when.isoformat(timespec="seconds")
    return {"kind": "kp", "id": f"{timestamp}#{source}", "observed_at": timestamp,
            "kp": kp, "source": source, "expires_at": int(when.timestamp()) + 7 * 86400}


def observations(noaa, nasa):
    if not isinstance(noaa, list):
        raise ValueError("Expected a list of NOAA observations")
    if noaa and isinstance(noaa[0], list):
        heading, *rows = noaa
        stamp, kp = heading.index("time_tag"), heading.index("Kp")
        for row in rows:
            yield normalize(row[stamp], row[kp], "NOAA")
    else:
        for row in noaa:
            yield normalize(row["time_tag"], row["Kp"], "NOAA")
    for storm in nasa:
        for sample in storm.get("allKpIndex", []):
            yield normalize(sample["observedTime"], sample["kpIndex"], "NASA")


def ingest(event, context):
    table = boto3.resource("dynamodb").Table(os.environ["WEATHER_TABLE"])
    nasa_key = os.environ.get("NASA_API_KEY")
    nasa = fetch_json(NASA + "?" + urlencode({"api_key": nasa_key})) if nasa_key else []
    now = datetime.now(timezone.utc).timestamp()
    items = sorted(observations(fetch_json(NOAA), nasa), key=lambda item: item["id"])[-50:]
    written = 0
    for item in items:
        if item["expires_at"] <= now:
            continue
        try:
            table.put_item(Item=item, ConditionExpression="attribute_not_exists(id)")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            continue
        written += 1
        topic = os.environ.get("ALERT_TOPIC")
        if item["kp"] >= 5 and topic:
            boto3.client("sns").publish(
                TopicArn=topic, Message=f'{item["source"]} Kp {item["kp"]} at {item["observed_at"]}'
            )
    logger.info("Persisted %d space weather observations", written)
    return {"written": written}


def latest(event, context):
    table = boto3.resource("dynamodb").Table(os.environ["WEATHER_TABLE"])
    cutoff = datetime.fromtimestamp(datetime.now(timezone.utc).timestamp() - 7 * 86400, timezone.utc)
    result = table.query(
        KeyConditionExpression=Key("kind").eq("kp") & Key("id").gt(cutoff.isoformat(timespec="seconds") + "~"),
        ScanIndexForward=False,
        Limit=20,
    )
    items = [{**item, "kp": float(item["kp"]), "expires_at": int(item["expires_at"])}
             for item in result["Items"]]
    return {"statusCode": 200, "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": json.dumps(items)}
