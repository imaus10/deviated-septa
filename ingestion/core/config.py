"""Strict runtime configuration shared by ingestion modules.

Local runs load the repo-root `.env` once at import (existing environment
variables win; a missing file is a no-op). Production supplies the same values
through systemd's `EnvironmentFile`.
"""

import os
from pathlib import Path

from dotenv import load_dotenv

INGESTION_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = INGESTION_DIR.parent / ".env"

load_dotenv(ENV_FILE)


def _build_paths(env) -> tuple[Path, Path, Path]:
    data_dir = Path(env.get("SEPTA_DATA_DIR") or INGESTION_DIR / "data")
    state_dir = Path(env.get("SEPTA_STATE_DIR") or INGESTION_DIR / "state")
    return data_dir, state_dir, state_dir / "static.db"


DATA_DIR, STATE_DIR, STATIC_DB = _build_paths(os.environ)


def bucket() -> str:
    bucket_name = os.environ.get("S3_BUCKET")
    if not bucket_name:
        raise RuntimeError("S3_BUCKET is required")
    return bucket_name


def environment_from_bucket(bucket_name: str) -> str:
    return bucket_name.rsplit("-", 1)[-1]


def environment() -> str:
    return environment_from_bucket(bucket())


def sns_topic_arn() -> str | None:
    topic = os.environ.get("SNS_TOPIC_ARN")
    if topic:
        return topic
    if environment() == "prod":
        raise RuntimeError("SNS_TOPIC_ARN is required in prod")
    return None
