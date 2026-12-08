import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from botocore.exceptions import ClientError

import boto3
from moto import mock_aws

from backend.operations import claim, dispatch
from backend.weather import ingest, latest, normalize, observations
from local_services import create_services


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
    def setUp(self):
        settings, self.queue = create_services()
        self.enterContext(patch.dict(os.environ, {**settings, "NASA_API_KEY": ""}))
        self.table = boto3.resource("dynamodb").Table("weather")
        self.sqs = boto3.client("sqs")
        self.now = datetime.now(timezone.utc).isoformat()
        self.feed = [{"time_tag": self.now, "Kp": "5.33"}, {"time_tag": "2000-01-01", "Kp": "9"}]

    def ingest_feed(self):
        with patch("backend.weather.fetch_json", return_value=self.feed):
            return ingest({}, None)

    def test_archival_and_repeat_ingestion_and_dispatch(self):
        self.assertEqual(self.ingest_feed()["ObservationsWritten"], 1)
        self.feed[0]["Kp"] = "6.33"
        self.assertEqual(self.ingest_feed()["ObservationsWritten"], 0)
        self.assertEqual(json.loads(latest({}, None)["body"])[0]["kp"], 5.33)
        s3 = boto3.client("s3")
        bucket = os.environ["ARCHIVE_BUCKET"]
        objects = s3.list_objects_v2(Bucket=bucket)["Contents"]
        self.assertEqual(len(objects), 1)
        archived = s3.get_object(Bucket=bucket, Key=objects[0]["Key"])
        self.assertEqual(archived["ServerSideEncryption"], "AES256")
        self.assertEqual(json.load(archived["Body"])["kp"], "5.33")
        self.assertEqual(dispatch({}, None)["AlertsPublished"], 1)
        self.assertEqual(dispatch({}, None)["AlertsPublished"], 0)
        messages = self.sqs.receive_message(QueueUrl=self.queue, MaxNumberOfMessages=10)["Messages"]
        self.assertEqual(len(messages), 1)
        event = json.loads(messages[0]["Body"])
        self.assertEqual(len(event["event_id"]), 64)
        self.assertIn("5.33", event["message"])

    def test_publish_failure_reschedules_durably_with_same_event_id(self):
        self.ingest_feed()
        sns = boto3.client("sns")
        fail = ClientError({"Error": {"Code": "InternalError", "Message": "synthetic"}}, "Publish")
        cloudwatch = boto3.client("cloudwatch")
        with patch("backend.operations.boto3.client", side_effect={"sns": sns, "cloudwatch": cloudwatch}.__getitem__):
            with patch.object(sns, "publish", side_effect=[fail, {"MessageId": "local"}]) as publish:
                with self.assertLogs("backend.operations", level="ERROR"):
                    self.assertEqual(dispatch({}, None)["AlertPublishFailures"], 1)
                self.assertEqual(dispatch({}, None)["DueAlerts"], 0)
                alert = self.table.query(KeyConditionExpression="kind = :kind",
                                         ExpressionAttributeValues={":kind": "alert"})["Items"][0]
                self.assertEqual(alert["attempts"], 1)
                self.assertNotIn("expires_at", alert)
                with patch("backend.operations.time.time", return_value=float(alert["due_at"])):
                    self.assertEqual(dispatch({}, None)["AlertsPublished"], 1)
                self.assertEqual(publish.call_args_list[0], publish.call_args_list[1])

    def test_solar_wind_validates_samples_archives_and_never_creates_alerts(self):
        from backend.weather import ingest_solar_wind, latest_solar_wind
        valid = {"time_tag": self.now, "active": True, "proton_density": "4.9",
                 "proton_speed": "520", "proton_temperature": "56000"}
        feed = [valid, {**valid, "proton_density": None}, {**valid, "active": False}]
        with patch("backend.weather.fetch_json", return_value=feed):
            self.assertEqual(ingest_solar_wind({}, None)["ObservationsWritten"], 1)
            self.assertEqual(ingest_solar_wind({}, None)["ObservationsWritten"], 0)
        row = json.loads(latest_solar_wind({}, None)["body"])[0]
        self.assertEqual((row["speed_km_s"], row["density_cm3"], row["temperature_k"]), (520, 4.9, 56000))
        self.assertEqual(json.loads(latest({}, None)["body"]), [])
        self.assertEqual(dispatch({}, None)["DueAlerts"], 0)
        archived = boto3.client("s3").list_objects_v2(Bucket=os.environ["ARCHIVE_BUCKET"],
                                                      Prefix="observations/solar-wind/")
        self.assertEqual(archived["KeyCount"], 1)

    def test_replay_recovers_when_database_write_fails_after_archive(self):
        fail = ClientError({"Error": {"Code": "InternalServerError", "Message": "synthetic"}},
                           "TransactWriteItems")
        with patch("backend.weather.persist_observation", side_effect=fail):
            with self.assertRaises(ClientError):
                self.ingest_feed()
        self.assertEqual(self.table.scan()["Count"], 0)
        self.assertEqual(dispatch({}, None)["DueAlerts"], 0)
        self.assertEqual(self.ingest_feed()["ObservationsWritten"], 1)
        self.assertEqual(dispatch({}, None)["AlertsPublished"], 1)
        self.assertEqual(boto3.client("s3").list_objects_v2(Bucket=os.environ["ARCHIVE_BUCKET"])["KeyCount"], 1)

    def test_lease_blocks_another_worker_then_can_be_reclaimed(self):
        self.ingest_feed()
        item = normalize(self.now, 5.33, "NOAA")
        key = {"kind": "alert", "id": item["id"]}
        self.assertIsNotNone(claim(self.table, key, 100, "first"))
        self.assertIsNone(claim(self.table, key, 101, "second"))
        self.assertEqual(claim(self.table, key, 220, "second")["attempts"], 2)

    def test_metrics_record_success_and_ingestion_error(self):
        self.ingest_feed()
        with patch("backend.weather.fetch_json", side_effect=ValueError("synthetic")):
            with self.assertRaises(ValueError):
                ingest({}, None)
        metrics = boto3.client("cloudwatch").list_metrics(Namespace="SpaceWeather")["Metrics"]
        self.assertTrue({"Runs", "Errors", "DurationMs", "ObservationsWritten"}
                        <= {metric["MetricName"] for metric in metrics})
        now = datetime.now(timezone.utc)
        points = boto3.client("cloudwatch").get_metric_statistics(
            Namespace="SpaceWeather", MetricName="Errors", Dimensions=[{"Name": "Operation", "Value": "Ingest"}],
            StartTime=now - timedelta(minutes=5), EndTime=now + timedelta(minutes=5),
            Period=60, Statistics=["Sum"],
        )["Datapoints"]
        self.assertEqual(sum(point["Sum"] for point in points), 1)
