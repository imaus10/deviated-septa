"""S3 upload client for the ingestion pipeline.

Credentials come from explicit env vars (S3_ACCESS_KEY_ID /
S3_SECRET_ACCESS_KEY) so boto3 never falls back to the default credential
chain and accidentally uploads with the admin key. S3 is best-effort: the
local state/ files are always the source of truth, so upload failures warn
but never crash the poll cycle.
"""

import json
import os

import boto3
from botocore.config import Config
import pyarrow.fs as pa_fs

import core.config as config
from core.constants import AWS_REGION

# Safe-ish timeouts for ranged parquet reads over the Pi's flaky WiFi: a stuck
# request fails fast instead of hanging a cron/restore path indefinitely.
FS_CONNECT_TIMEOUT = 10.0
FS_REQUEST_TIMEOUT = 120.0


def full_path(key: str) -> str:
    """Absolute S3 path (`bucket/key`) for pyarrow filesystem reads.

    pyarrow's S3FileSystem treats the first path component as the bucket, so
    archive keys need the bucket name prepended.
    """
    return f"{config.bucket()}/{key}"


def filesystem() -> pa_fs.S3FileSystem:
    """pyarrow filesystem for reading parquet directly from S3.

    Explicit creds from the S3_* env vars (never the default credential chain),
    matching _make_client. Used by restore to stream archives without staging
    them on disk.
    """
    return pa_fs.S3FileSystem(
        access_key=os.environ["S3_ACCESS_KEY_ID"],
        secret_key=os.environ["S3_SECRET_ACCESS_KEY"],
        region=AWS_REGION,
        connect_timeout=FS_CONNECT_TIMEOUT,
        request_timeout=FS_REQUEST_TIMEOUT,
    )


def _make_client() -> boto3.client:
    return boto3.client(
        "s3",
        region_name=AWS_REGION,
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
        config=Config(retries={"mode": "standard", "max_attempts": 5}),
    )


def object_exists(key: str, *, client=None) -> bool:
    """True if the key exists in the configured bucket. False on any error.

    Errors are treated as "does not exist" so callers skip/re-upload without
    blocking on a transient S3 hiccup.
    """
    bucket = config.bucket()
    client = client or _make_client()
    try:
        client.head_object(Bucket=bucket, Key=key)
        return True
    except Exception:
        return False


def read_json(key: str, *, client=None) -> dict | None:
    """Read + parse a JSON object from the configured bucket. None if missing.

    Only a missing key (NoSuchKey/404) maps to None; any other error propagates
    so a restore/DR read fails loudly instead of silently treating a transient S3
    problem as "no chronicle for this date."
    """
    bucket = config.bucket()
    client = client or _make_client()
    try:
        body = client.get_object(Bucket=bucket, Key=key)["Body"].read()
    except client.exceptions.NoSuchKey:
        return None
    return json.loads(body)


def upload(
    key: str,
    path,
    *,
    cache_control: str | None = None,
    content_type: str = "application/json",
    content_encoding: str | None = None,
) -> bool:
    """Best-effort upload to the configured bucket; local files remain truth.

    Botocore handles transient retries. Configuration and client-creation errors
    propagate. A failed transfer warns and returns False rather than failing the
    poll cycle.
    """
    extra = {}
    if cache_control:
        extra["CacheControl"] = cache_control
    if content_type:
        extra["ContentType"] = content_type
    if content_encoding:
        extra["ContentEncoding"] = content_encoding
    bucket = config.bucket()
    client = _make_client()
    try:
        client.upload_file(str(path), bucket, key, ExtraArgs=extra or None)
        return True
    except Exception as e:
        print(f"  [s3] upload failed for {key}: {e}", flush=True)
        return False


def list_objects(prefix: str, *, client=None) -> list[str]:
    """List object keys under a prefix, handling pagination."""
    bucket = config.bucket()
    client = client or _make_client()
    keys = []
    kwargs = {"Bucket": bucket, "Prefix": prefix}
    while True:
        resp = client.list_objects_v2(**kwargs)
        for obj in resp.get("Contents", []):
            keys.append(obj["Key"])
        if not resp.get("IsTruncated"):
            return keys
        kwargs["ContinuationToken"] = resp.get("NextContinuationToken")


def download_file(
    local_path,
    key: str,
    *,
    client=None,
) -> None:
    """Download a key from the configured bucket to a local file."""
    bucket = config.bucket()
    client = client or _make_client()
    client.download_file(bucket, key, str(local_path))


def delete_object(
    key: str,
    *,
    client=None,
) -> None:
    """Delete a key from the configured bucket (recovery + snapshot cleanup)."""
    bucket = config.bucket()
    client = client or _make_client()
    client.delete_object(Bucket=bucket, Key=key)