"""Strict runtime configuration tests."""

import pytest

import core.config as config


def test_build_paths_defaults():
    data_dir, state_dir, static_db = config._build_paths({})

    assert data_dir == config.INGESTION_DIR / "data"
    assert state_dir == config.INGESTION_DIR / "state"
    assert static_db == state_dir / "static.db"


def test_build_paths_env_overrides(tmp_path):
    data_dir = tmp_path / "custom-data"
    state_dir = tmp_path / "custom-state"

    built_data_dir, built_state_dir, static_db = config._build_paths(
        {
            "SEPTA_DATA_DIR": str(data_dir),
            "SEPTA_STATE_DIR": str(state_dir),
        }
    )

    assert built_data_dir == data_dir
    assert built_state_dir == state_dir
    assert static_db == state_dir / "static.db"


class TestBucketAndEnvironment:
    def test_derives_environment_from_bucket(self):
        assert config.environment_from_bucket("deviated-septa-prod") == "prod"
        assert config.environment_from_bucket("deviated-septa-dev") == "dev"

    def test_environment_requires_bucket(self, monkeypatch):
        monkeypatch.delenv("S3_BUCKET", raising=False)
        with pytest.raises(RuntimeError, match="S3_BUCKET is required"):
            config.environment()

    def test_bucket_rejects_empty_value(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "")
        with pytest.raises(RuntimeError, match="S3_BUCKET is required"):
            config.bucket()


class TestSnsTopicArn:
    def test_returns_topic_when_set(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        monkeypatch.setenv("SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123456789012:t")
        assert config.sns_topic_arn() == "arn:aws:sns:us-east-1:123456789012:t"

    def test_required_in_prod(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
        with pytest.raises(RuntimeError, match="SNS_TOPIC_ARN is required in prod"):
            config.sns_topic_arn()

    def test_optional_in_dev(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "deviated-septa-dev")
        monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
        assert config.sns_topic_arn() is None
