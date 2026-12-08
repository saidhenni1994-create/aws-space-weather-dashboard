"""Create disposable service fixtures inside a caller's Moto context."""
import boto3

ARCHIVE = "space-weather-local-archive"


def create_services():
    boto3.resource("dynamodb").create_table(
        TableName="weather",
        KeySchema=[{"AttributeName": "kind", "KeyType": "HASH"}, {"AttributeName": "id", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": "kind", "AttributeType": "S"},
                              {"AttributeName": "id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    boto3.client("s3").create_bucket(Bucket=ARCHIVE)
    sns = boto3.client("sns")
    topic = sns.create_topic(Name="storm-alerts.fifo", Attributes={"FifoTopic": "true"})["TopicArn"]
    sqs = boto3.client("sqs")
    queue = sqs.create_queue(QueueName="storm-alerts.fifo", Attributes={"FifoQueue": "true"})["QueueUrl"]
    arn = sqs.get_queue_attributes(QueueUrl=queue, AttributeNames=["QueueArn"])["Attributes"]["QueueArn"]
    sns.subscribe(TopicArn=topic, Protocol="sqs", Endpoint=arn, Attributes={"RawMessageDelivery": "true"})
    return {"WEATHER_TABLE": "weather", "ARCHIVE_BUCKET": ARCHIVE, "ALERT_TOPIC": topic}, queue
