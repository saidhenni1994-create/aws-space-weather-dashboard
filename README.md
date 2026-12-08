# AWS Space Weather Dashboard

A Python dashboard for planetary Kp and NOAA solar wind plasma readings with S3 archival, CloudWatch telemetry, and a durable alert outbox. The local demo uses synthetic NOAA-format observations and Moto. The SAM template is an **undeployed AWS reference architecture**. Local tests and screenshots require no AWS credentials or cloud resources.

![Desktop view of the local dashboard with Kp readings, archived object count, and metric series count](docs/dashboard-desktop.png)

<details>
<summary>Mobile dashboard</summary>

![Mobile view of the local Space Weather Dashboard](docs/dashboard-mobile.png)

</details>

## Run locally

Use Python 3.12.

```sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements-test.txt
AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true python -m unittest discover -s tests -v
python local_dashboard.py
```

Open http://127.0.0.1:3001/ for the dashboard or http://127.0.0.1:3001/observations for JSON. The demo seeds four synthetic Kp readings and three solar wind samples, archives them, publishes one storm alert to a simulated FIFO queue, and displays counts obtained from the mock service APIs. All local state resets on exit. GitHub Actions runs the same tests in Moto.

## Architecture

```mermaid
flowchart LR
  Scheduler[EventBridge schedules] --> Collect[Ingestion Lambda]
  Scheduler --> Dispatch[Alert dispatcher Lambda]
  NOAA --> Collect
  NOAA --> Wind[Solar wind collector]
  Wind --> Archive
  Wind --> DB
  NASA[NASA DONKI optional] --> Collect
  Collect --> Archive[Private S3 archive]
  Collect -->|Atomic reading and outbox write| DB[(DynamoDB)]
  Dispatch -->|Lease, retry, delivery marker| DB
  Dispatch --> SNS[SNS FIFO topic]
  SNS --> Queue[SQS FIFO alert queue]
  SNS --> DLQ[SQS subscription dead-letter queue]
  API[API Gateway] --> Read[Read Lambda]
  Read --> DB
  Collect --> CW[CloudWatch metrics, dashboard and alarms]
  Dispatch --> CW
```

| Feature | Implemented and tested locally | Undeployed AWS reference |
| --- | --- | --- |
| Ingestion and read API | NOAA and optional NASA formats, UTC normalization, bounded DynamoDB queries and deduplication | Scheduled Lambda and HTTP API |
| Archival | One normalized JSON object per source and timestamp, conditional writes and SSE-S3 request | Private encrypted S3 bucket with 90-day expiration |
| Monitoring | Structured logs and Boto3 metric writes against Moto, including error metrics | CloudWatch dashboard and alarms, with namespace-scoped write permissions |
| Alerts | Atomic outbox, conditional leases, exponential backoff, and FIFO publish and receive through Moto | Independent dispatcher schedule, SNS FIFO topic, FIFO SQS subscription and subscription dead-letter queue |

The separate NOAA real-time solar wind collector selects valid samples from the active spacecraft. It stores speed, density and temperature under their own observation type and archive prefix. It never creates storm alerts. The local demo exercises both collectors with synthetic fixtures, and `/solar-wind` serves the plasma JSON. The reference alarms have no notification actions configured. The alert queue is the delivery endpoint and has no downstream consumer configured.

## Retention and delivery semantics

S3 keys follow `observations/<source>/<UTC date>/<timestamp>.json`. Ingestion archives a normalized record before attempting the DynamoDB transaction. A replay can finish a failed transaction without replacing the existing archive. An S3 success followed by a database failure can leave an archive-only record until the feed is replayed. The collector processes up to 50 recent readings per poll. DynamoDB readings expire after seven days, and queries enforce the window even before asynchronous TTL deletion.

A Kp reading of at least 5 creates an alert in the same DynamoDB transaction as the observation. Existing observations are left intact and do not trigger retroactive alerts. The dispatcher checks the outbox independently of ingestion and claims work with a two-minute conditional lease. Publish failures retry after 1, 2, 4, 8, then at most 15 minutes. Pending entries have no TTL. Successful delivery to SNS records a completion marker with a 30-day TTL. For a larger workload, index scheduled entries by due time to avoid scanning historical alerts within the outbox partition.

The observation ID yields a stable event and FIFO deduplication ID. Repeated ingestion and dispatch skip work that has already been recorded. An ambiguous publish or a crash between SNS acceptance and the completion write can replay an event. SNS FIFO suppresses duplicates within its five-minute deduplication window. Consumers must deduplicate by event ID if they require idempotent processing outside that window. The local suite exercises the event ID, retries, and queue receipt. Moto does not validate real SNS/SQS redrive, CloudWatch alarm evaluation, or IAM enforcement.

## Troubleshooting

- **Stale dashboard.** Compare the newest UTC observation with the feed and inspect ingestion errors and Lambda logs. The scheduled ingestion supports optional NASA credentials via `NASA_API_KEY`. The local demo never reads a live feed.
- **Missing archives.** Check the ingestion error metric and the S3 prefix, bucket permissions, and object encryption. A conditional-write conflict for an existing key is expected on replay.
- **Delayed alerts.** Check `AlertPublishFailures`, `DueAlerts`, the outbox entry’s attempt counter and due time, and the FIFO queues. SNS acceptance and subscriber processing are separate. Inspect subscription dead letters if SNS cannot deliver to the alert queue.
- **Missing metrics.** Check the structured logs for CloudWatch errors, the `SpaceWeather` namespace and `Operation` dimension, and the namespace-scoped IAM policy. Telemetry failures do not roll back successful writes.
