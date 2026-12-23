"""SNS notification client for host-side failure alerts.

Credentials come from explicit env vars (S3_ACCESS_KEY_ID /
S3_SECRET_ACCESS_KEY) so boto3 never falls back to the default credential
chain, matching core/s3.py. Notifications are best-effort: a failed email must
never break a poll cycle.
"""

import os

import boto3

import core.config as config
from core.constants import AWS_REGION

MAX_SUBJECT_CHARS = 100


def _make_client() -> boto3.client:
    return boto3.client(
        "sns",
        region_name=AWS_REGION,
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
    )


def publish(subject: str, body: str) -> bool:
    """Publish an SNS email; return True on success, False if skipped/failed."""
    topic = config.sns_topic_arn()
    if not topic:
        print("  [notify] SNS_TOPIC_ARN unset — skipping notification", flush=True)
        return False
    try:
        client = _make_client()
        client.publish(
            TopicArn=topic,
            Subject=str(subject)[:MAX_SUBJECT_CHARS],
            Message=str(body),
        )
        return True
    except Exception as e:
        print(f"  [notify] publish failed: {e}", flush=True)
        return False
