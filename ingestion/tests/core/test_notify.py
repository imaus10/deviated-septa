"""SNS notification client tests — boto3 is monkeypatched out."""

import pytest

import core.notify as notify


class FakeSNSClient:
    def __init__(self):
        self.calls = []

    def publish(self, **kwargs):
        self.calls.append(kwargs)


def _set_env(monkeypatch, **kw):
    for k, v in kw.items():
        monkeypatch.setenv(k, v)


class TestPublish:
    def test_publishes_with_explicit_creds_and_fixed_region(self, monkeypatch):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-prod",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
            S3_REGION="us-west-2",
            SNS_TOPIC_ARN="arn:aws:sns:us-west-2:123456789012:t",
        )
        calls = []
        fake = FakeSNSClient()

        def fake_client(*args, **kwargs):
            calls.append((args, kwargs))
            return fake

        monkeypatch.setattr(notify.boto3, "client", fake_client)

        assert notify.publish("subject", "body") is True

        args, kwargs = calls[0]
        assert args == ("sns",)
        assert kwargs["aws_access_key_id"] == "AK"
        assert kwargs["aws_secret_access_key"] == "SK"
        assert kwargs["region_name"] == "us-east-1"
        assert "profile_name" not in kwargs
        assert fake.calls == [
            {
                "TopicArn": "arn:aws:sns:us-west-2:123456789012:t",
                "Subject": "subject",
                "Message": "body",
            }
        ]

    def test_truncates_subject_to_100_chars(self, monkeypatch):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-dev",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
            SNS_TOPIC_ARN="arn:aws:sns:us-east-1:123456789012:t",
        )
        fake = FakeSNSClient()
        monkeypatch.setattr(notify.boto3, "client", lambda *a, **k: fake)

        assert notify.publish("x" * 200, "body") is True
        assert len(fake.calls[0]["Subject"]) == 100

    def test_missing_topic_skips_in_dev(self, monkeypatch, capsys):
        _set_env(monkeypatch, S3_BUCKET="deviated-septa-dev")
        monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
        monkeypatch.setattr(
            notify.boto3,
            "client",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no client")),
        )

        assert notify.publish("s", "b") is False
        assert "SNS_TOPIC_ARN unset" in capsys.readouterr().out

    def test_missing_topic_required_in_prod(self, monkeypatch):
        _set_env(monkeypatch, S3_BUCKET="deviated-septa-prod")
        monkeypatch.delenv("SNS_TOPIC_ARN", raising=False)
        with pytest.raises(RuntimeError, match="SNS_TOPIC_ARN is required in prod"):
            notify.publish("s", "b")

    def test_publish_failure_is_swallowed(self, monkeypatch, capsys):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-dev",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
            SNS_TOPIC_ARN="arn:aws:sns:us-east-1:123456789012:t",
        )

        class Boom:
            def publish(self, **kwargs):
                raise RuntimeError("sns down")

        monkeypatch.setattr(notify.boto3, "client", lambda *a, **k: Boom())

        assert notify.publish("s", "b") is False
        assert "publish failed" in capsys.readouterr().out

    def test_requires_explicit_credentials(self, monkeypatch, capsys):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-dev",
            SNS_TOPIC_ARN="arn:aws:sns:us-east-1:123456789012:t",
        )
        monkeypatch.delenv("S3_ACCESS_KEY_ID", raising=False)
        monkeypatch.delenv("S3_SECRET_ACCESS_KEY", raising=False)

        assert notify.publish("s", "b") is False
        assert "publish failed" in capsys.readouterr().out
