"""Run deterministic HTTP dashboard backed by local Moto services."""
import html
import json
import os
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import boto3
from moto import mock_aws

from backend import weather


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in {"/", "/observations"}:
            self.send_error(404)
            return
        payload = weather.latest({}, None)["body"]
        content_type = "application/json"
        if self.path == "/":
            rows = "".join(
                "<tr>" + "".join(f"<td>{html.escape(str(row[key]))}</td>"
                                 for key in ("observed_at", "source", "kp")) + "</tr>"
                for row in json.loads(payload)
            )
            payload = f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Space Weather Dashboard</title><style>
body{{font:1rem system-ui;background:#101c2d;color:#f2f6ff;margin:2rem auto;padding:0 1rem;max-width:48rem}}
table{{width:100%;border-collapse:collapse;text-align:left}} th,td{{padding:.5rem;border-bottom:1px solid #526477}}
a{{color:#bdf78e}} td:first-child{{overflow-wrap:anywhere}}
</style><main><h1>Space Weather Dashboard</h1><p>Local demo using synthetic observations.</p>
<table><caption>Recent planetary Kp readings</caption><thead><tr><th scope="col">UTC observation</th><th scope="col">Source format</th><th scope="col">Kp</th></tr></thead>
<tbody>{rows}</tbody></table><p><a href="/observations">View JSON API</a></p></main></html>"""
            content_type = "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.end_headers()
        self.wfile.write(payload.encode())


if __name__ == "__main__":
    os.environ.update(AWS_DEFAULT_REGION="us-east-1", WEATHER_TABLE="weather")
    with mock_aws():
        boto3.resource("dynamodb").create_table(
            TableName="weather",
            KeySchema=[{"AttributeName": "kind", "KeyType": "HASH"}, {"AttributeName": "id", "KeyType": "RANGE"}],
            AttributeDefinitions=[{"AttributeName": "kind", "AttributeType": "S"},
                                  {"AttributeName": "id", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        os.environ["ALERT_TOPIC"] = boto3.client("sns").create_topic(Name="demo-alerts")["TopicArn"]
        now = datetime.now(timezone.utc)
        feed = [["time_tag", "Kp"]] + [[(now - timedelta(hours=index)).isoformat(), value]
                                       for index, value in enumerate(("5.33", "4.00", "3.33", "2.67"))]
        with patch.dict(os.environ, {"NASA_API_KEY": ""}), patch.object(weather, "fetch_json", return_value=feed):
            weather.ingest({}, None)
        with HTTPServer(("127.0.0.1", 3001), Dashboard) as server:
            server.serve_forever()
