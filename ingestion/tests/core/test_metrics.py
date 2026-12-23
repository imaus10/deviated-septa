"""CloudWatch metric publisher tests — boto3 is monkeypatched out."""

import core.metrics as metrics


class FakeCWClient:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kwargs):
        self.calls.append(kwargs)


def _set_env(monkeypatch, **kw):
    for k, v in kw.items():
        monkeypatch.setenv(k, v)


class TestPutMetrics:
    def test_batches_metrics_with_namespace_and_environment(self, monkeypatch):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-prod",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
        )
        monkeypatch.delenv("S3_REGION", raising=False)
        client_calls = []

        fake = FakeCWClient()

        def fake_client(*args, **kwargs):
            client_calls.append((args, kwargs))
            return fake

        monkeypatch.setattr(metrics.boto3, "client", fake_client)

        assert metrics.put_metrics(
            {
                "PollerSuccess": 1,
                "CycleDurationSeconds": 12.5,
                "FeedAgeSeconds": None,
            }
        ) is True

        args, kwargs = client_calls[0]
        assert args == ("cloudwatch",)
        assert kwargs["region_name"] == "us-east-1"
        assert kwargs["aws_access_key_id"] == "AK"
        assert kwargs["aws_secret_access_key"] == "SK"
        assert len(fake.calls) == 1
        call = fake.calls[0]
        assert call["Namespace"] == "DeviatedSepta"
        assert call["MetricData"] == [
            {
                "MetricName": "PollerSuccess",
                "Value": 1.0,
                "Unit": "Count",
                "Dimensions": [{"Name": "Environment", "Value": "prod"}],
            },
            {
                "MetricName": "CycleDurationSeconds",
                "Value": 12.5,
                "Unit": "Seconds",
                "Dimensions": [{"Name": "Environment", "Value": "prod"}],
            },
        ]

    def test_ignores_region_env(self, monkeypatch):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-dev",
            S3_REGION="eu-west-1",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
        )
        calls = []
        monkeypatch.setattr(
            metrics.boto3,
            "client",
            lambda *a, **k: calls.append(k) or FakeCWClient(),
        )

        assert metrics.put_metrics({"ArchiverSuccess": 1}) is True
        assert calls[0]["region_name"] == "us-east-1"

    def test_empty_or_none_metrics_skips_api(self, monkeypatch):
        monkeypatch.setattr(
            metrics.boto3,
            "client",
            lambda *a, **k: (_ for _ in ()).throw(AssertionError("no client")),
        )

        assert metrics.put_metrics({}) is True
        assert metrics.put_metrics({"FeedAgeSeconds": None}) is True

    def test_publish_failure_is_swallowed(self, monkeypatch, capsys):
        _set_env(
            monkeypatch,
            S3_BUCKET="deviated-septa-prod",
            S3_REGION="eu-west-1",
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
        )

        class Boom:
            def put_metric_data(self, **kwargs):
                raise RuntimeError("cw down")

        monkeypatch.setattr(metrics.boto3, "client", lambda *a, **k: Boom())

        assert metrics.put_metrics({"PollerSuccess": 1}) is False
        assert "publish failed" in capsys.readouterr().out

    def test_missing_bucket_is_swallowed(self, monkeypatch, capsys):
        _set_env(
            monkeypatch,
            S3_ACCESS_KEY_ID="AK",
            S3_SECRET_ACCESS_KEY="SK",
        )
        monkeypatch.delenv("S3_BUCKET", raising=False)
        monkeypatch.delenv("S3_REGION", raising=False)
        monkeypatch.setattr(metrics.boto3, "client", lambda *a, **k: FakeCWClient())

        assert metrics.put_metrics({"PollerSuccess": 1}) is False
        assert "publish failed" in capsys.readouterr().out
