"""CloudWatch custom-metric publisher.

Batches all metric points for a cycle into one PutMetricData call, using
explicit S3_* credentials/region (never the default credential chain).
Publishing is best-effort: missing metric data on a failed cycle is itself the
signal, and a metrics outage must never break the poll cycle.
"""

import os

import boto3

import core.config as config
from core.constants import AWS_REGION

NAMESPACE = "DeviatedSepta"

METRIC_UNITS = {
    "PollerSuccess": "Count",
    "ArchiverSuccess": "Count",
    "CycleDurationSeconds": "Seconds",
    "FeedAgeSeconds": "Seconds",
}


def _make_client() -> boto3.client:
    return boto3.client(
        "cloudwatch",
        region_name=AWS_REGION,
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
    )


def put_metrics(metrics: dict[str, float | int | None]) -> bool:
    """Publish a batch of metric values for this cycle; best-effort."""
    points = [(name, value) for name, value in (metrics or {}).items() if value is not None]
    if not points:
        return True
    try:
        client = _make_client()
        env = config.environment()
        metric_data = []
        for name, value in points:
            entry = {
                "MetricName": name,
                "Value": float(value),
                "Dimensions": [{"Name": "Environment", "Value": env}],
            }
            unit = METRIC_UNITS.get(name)
            if unit:
                entry["Unit"] = unit
            metric_data.append(entry)
        client.put_metric_data(Namespace=NAMESPACE, MetricData=metric_data)
        return True
    except Exception as e:
        print(f"  [metrics] publish failed: {e}", flush=True)
        return False
