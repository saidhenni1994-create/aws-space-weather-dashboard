"""Normalize fixed public feeds and persist a bounded set of observations."""
import json
import os
from urllib.parse import urlencode
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from urllib.request import urlopen

import boto3
from boto3.dynamodb.conditions import Key
try:
    from .operations import archive_observation, monitored, persist_observation
except ImportError:  # Lambda loads weather as a top-level module.
    from operations import archive_observation, monitored, persist_observation

NOAA = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"
NASA = "https://api.nasa.gov/DONKI/GST"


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


@monitored("Ingest")
def ingest(event, context):
    table = boto3.resource("dynamodb").Table(os.environ["WEATHER_TABLE"])
    nasa_key = os.environ.get("NASA_API_KEY")
    nasa = fetch_json(NASA + "?" + urlencode({"api_key": nasa_key})) if nasa_key else []
    now = datetime.now(timezone.utc).timestamp()
    items = sorted(observations(fetch_json(NOAA), nasa), key=lambda item: item["id"])[-50:]
    metrics = {"ObservationsWritten": 0, "ObservationsProcessed": 0}
    for item in items:
        if item["expires_at"] <= now:
            continue
        archive_observation(item)
        metrics["ObservationsProcessed"] += 1
        metrics["ObservationsWritten"] += persist_observation(table, item)
    return metrics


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
