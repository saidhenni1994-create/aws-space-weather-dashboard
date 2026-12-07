# AWS Space Weather Dashboard

A Python dashboard and AWS-compatible pipeline for planetary Kp readings. The local demo uses synthetic NOAA-format data and Moto. The AWS architecture has never been deployed.

```mermaid
flowchart LR
  EventBridge --> Collector[Ingestion Lambda]
  NOAA --> Collector
  NASA[NASA DONKI optional] --> Collector
  Collector --> DynamoDB
  Collector --> SNS
  API[API Gateway] --> Read[Read Lambda]
  Read --> DynamoDB
```

## Run locally

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-test.txt
AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true python -m unittest discover -s tests -v
python local_dashboard.py
```

Open http://127.0.0.1:3001/. The dashboard includes a JSON endpoint at `/observations`. GitHub Actions runs parser and Moto tests without upstream network calls or AWS credentials.

## Data contract and operations

NOAA provides the primary feed. The parser also accepts NASA DONKI GST observations when the ingestion environment has a NASA API key. The sample dashboard uses no key. Keep upstream credentials out of logs and source control. IAM limits the collector to table writes and topic publication and the API to table queries. The client uses fixed HTTPS feed origins, an eight-second timeout, and a payload size limit.

Timestamps are normalized to UTC. The source and timestamp identify a reading. A conditional write prevents duplicate entries on subsequent polls. Reads return up to 20 recent observations. Seven-day TTL is asynchronous, so the read path also checks the time window. Kp 5 or higher triggers an alert on first ingestion. If publishing fails after the record is written, the current design can miss an alert. A durable outbox or DynamoDB Streams consumer with retry and idempotency would address that failure mode.

For stale readings, check the scheduled invocation, upstream response and schema, then the last stored timestamp. For missing alerts, verify the Kp threshold, topic permission, and SNS subscriptions in the reference architecture. The sample covers Kp. Solar wind ingestion, a CloudWatch dashboard, and S3 archival remain extensions.
