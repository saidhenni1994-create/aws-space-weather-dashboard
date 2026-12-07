import json
import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import boto3
from moto import mock_aws

from backend.weather import ingest, latest, normalize, observations


class ParserTests(unittest.TestCase):
    def test_invalid_observations(self):
        for reading in ("NaN", 10, -1, None):
            with self.subTest(reading=reading), self.assertRaises(ValueError):
                normalize("2026-12-07T00:00:00Z", reading, "NOAA")

    def test_live_noaa_object_format_and_empty_feed(self):
        items = list(observations([{"time_tag": "2026-12-07T00:00:00", "Kp": 3.33}], []))
        self.assertEqual(str(items[0]["kp"]), "3.33")
        self.assertEqual(list(observations([], [])), [])

    def test_source_formats(self):
        items = list(observations([["time_tag", "Kp"], ["2026-12-07 00:00:00", "2"]],
                                  [{"allKpIndex": [{"observedTime": "2026-12-07T00:00:00Z", "kpIndex": 5}]}]))
        self.assertEqual([item["source"] for item in items], ["NOAA", "NASA"])
        self.assertEqual(items[0]["observed_at"], items[1]["observed_at"])


@mock_aws
class IntegrationTests(unittest.TestCase):
    def test_ingestion_query_deduplication_and_alert(self):
        table = boto3.resource("dynamodb").create_table(
            TableName="weather",
            KeySchema=[{"AttributeName": "kind", "KeyType": "HASH"}, {"AttributeName": "id", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "kind", "AttributeType": "S"},
                                  {"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        sns = boto3.client("sns")
        topic = sns.create_topic(Name="storm-alerts")["TopicArn"]
        now = datetime.now(timezone.utc).isoformat()
        feed = [["time_tag", "Kp"], ["2000-01-01T00:00:00Z", "9"], [now, "5.33"]]
        with patch.dict(os.environ, {"WEATHER_TABLE": table.name, "ALERT_TOPIC": topic, "NASA_API_KEY": ""}), \
             patch("backend.weather.fetch_json", return_value=feed), \
             patch.object(sns, "publish", wraps=sns.publish) as publish, \
             patch("backend.weather.boto3.client", return_value=sns):
            self.assertEqual(ingest({}, None), {"written": 1})
            self.assertEqual(ingest({}, None), {"written": 0})
            self.assertEqual(json.loads(latest({}, None)["body"])[0]["kp"], 5.33)
            publish.assert_called_once()
