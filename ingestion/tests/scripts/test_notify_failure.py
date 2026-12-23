"""Failure-notification script tests — subprocess and SNS are mocked."""

from types import SimpleNamespace

import pytest

import scripts.notify_failure as notify_failure

MONITOR_VARS = (
    "MONITOR_SERVICE_RESULT",
    "MONITOR_EXIT_CODE",
    "MONITOR_EXIT_STATUS",
    "MONITOR_INVOCATION_ID",
)


@pytest.fixture(autouse=True)
def _clear_monitor_env(monkeypatch):
    for name in MONITOR_VARS:
        monkeypatch.delenv(name, raising=False)


class TestNormalizeUnit:
    def test_appends_service_suffix(self):
        assert notify_failure.normalize_unit("septa-poller") == "septa-poller.service"

    def test_keeps_full_unit_name(self):
        assert notify_failure.normalize_unit("septa-poller.service") == "septa-poller.service"


class TestSubprocessCapture:
    def test_systemd_status_builds_show_command(self, monkeypatch):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(stdout="Result=exit-code\nExecMainStatus=1\n")

        monkeypatch.setattr(notify_failure.subprocess, "run", fake_run)

        out = notify_failure.systemd_status("septa-poller.service")

        assert "Result=exit-code" in out
        args, kwargs = calls[0]
        assert args == [
            "systemctl",
            "show",
            "septa-poller.service",
            "-p",
            "Result",
            "-p",
            "ExecMainStatus",
            "-p",
            "ActiveState",
            "-p",
            "SubState",
        ]
        assert kwargs["text"] is True
        assert kwargs["capture_output"] is True
        assert kwargs["check"] is False

    def test_journal_tail_builds_journalctl_command(self, monkeypatch):
        calls = []

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(stdout="line1\nline2\n")

        monkeypatch.setattr(notify_failure.subprocess, "run", fake_run)

        out = notify_failure.journal_tail("septa-poller.service")

        assert out == "line1\nline2"
        assert calls[0][0] == [
            "journalctl",
            "-u",
            "septa-poller.service",
            "-n",
            str(notify_failure.JOURNAL_LINES),
            "--no-pager",
        ]

    def test_journal_tail_scopes_to_failed_invocation(self, monkeypatch):
        calls = []
        invocation_id = "a" * 32

        def fake_run(args, **kwargs):
            calls.append((args, kwargs))
            return SimpleNamespace(stdout="scoped line\n")

        monkeypatch.setattr(notify_failure.subprocess, "run", fake_run)

        out = notify_failure.journal_tail(
            "septa-poller.service", invocation_id=invocation_id
        )

        assert out == "scoped line"
        assert calls[0][0] == [
            "journalctl",
            "-n",
            str(notify_failure.JOURNAL_LINES),
            "--no-pager",
            f"INVOCATION_ID={invocation_id}",
            "+",
            f"_SYSTEMD_INVOCATION_ID={invocation_id}",
        ]

    def test_command_failure_is_reported_in_output(self, monkeypatch):
        def boom(*args, **kwargs):
            raise FileNotFoundError("systemctl missing")

        monkeypatch.setattr(notify_failure.subprocess, "run", boom)

        out = notify_failure.systemd_status("septa-poller.service")
        assert "systemctl missing" in out
        assert "failed" in out


class TestMonitorEnvironment:
    def test_invocation_id_is_trimmed(self, monkeypatch):
        monkeypatch.setenv("MONITOR_INVOCATION_ID", "  abc123  ")
        assert notify_failure.monitor_invocation_id() == "abc123"

    def test_invocation_id_missing(self):
        assert notify_failure.monitor_invocation_id() is None

    def test_status_uses_monitor_variables(self, monkeypatch):
        monkeypatch.setenv("MONITOR_SERVICE_RESULT", "timeout")
        monkeypatch.setenv("MONITOR_EXIT_CODE", "killed")
        monkeypatch.setenv("MONITOR_EXIT_STATUS", "TERM")
        assert notify_failure.monitor_status() == (
            "Result=timeout\nExitCode=killed\nExitStatus=TERM"
        )

    def test_status_includes_only_set_fields(self, monkeypatch):
        monkeypatch.setenv("MONITOR_SERVICE_RESULT", "exit-code")
        assert notify_failure.monitor_status() == "Result=exit-code"

    def test_status_requires_result(self, monkeypatch):
        monkeypatch.setenv("MONITOR_EXIT_CODE", "exited")
        assert notify_failure.monitor_status() is None


class TestMessage:
    def test_subject_uses_bucket_environment(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        assert (
            notify_failure.build_subject("septa-poller.service")
            == "[deviated-septa-prod] failure: septa-poller.service"
        )

    def test_subject_requires_bucket(self, monkeypatch):
        monkeypatch.delenv("S3_BUCKET", raising=False)
        with pytest.raises(RuntimeError, match="S3_BUCKET is required"):
            notify_failure.build_subject("septa-poller.service")

    def test_body_contains_context_and_truncates(self, monkeypatch):
        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        monkeypatch.setattr(
            notify_failure.socket, "gethostname", lambda: "septa-poller-prod"
        )
        monkeypatch.setattr(
            notify_failure, "systemd_status", lambda unit: "Result=timeout"
        )
        monkeypatch.setattr(
            notify_failure, "journal_tail", lambda unit, invocation_id=None: "x" * 50000
        )

        body = notify_failure.build_body("septa-archiver.service")

        assert "Host: septa-poller-prod\n" in body
        assert "Time:" in body
        assert "Bucket: deviated-septa-prod" in body
        assert "Unit: septa-archiver.service" in body
        assert "systemctl show:\nResult=timeout" in body
        assert "Invocation:" not in body
        assert "Result=timeout" in body
        assert len(body) == notify_failure.MAX_BODY_CHARS
        assert body.endswith("...[truncated]")

    def test_body_scopes_to_failed_invocation(self, monkeypatch):
        invocation_id = "b" * 32
        seen = {}

        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        monkeypatch.setenv("MONITOR_INVOCATION_ID", invocation_id)
        monkeypatch.setenv("MONITOR_SERVICE_RESULT", "exit-code")
        monkeypatch.setenv("MONITOR_EXIT_CODE", "exited")
        monkeypatch.setenv("MONITOR_EXIT_STATUS", "1")
        monkeypatch.setattr(
            notify_failure.socket, "gethostname", lambda: "septa-poller-prod"
        )

        def unexpected_status(unit):
            raise AssertionError("systemctl show should not run")

        def fake_journal(unit, invocation_id=None):
            seen["journal"] = (unit, invocation_id)
            return "traceback line"

        monkeypatch.setattr(notify_failure, "systemd_status", unexpected_status)
        monkeypatch.setattr(notify_failure, "journal_tail", fake_journal)

        body = notify_failure.build_body("septa-poller.service")

        assert f"Invocation: {invocation_id}\n" in body
        assert (
            "systemd result:\n"
            "Result=exit-code\n"
            "ExitCode=exited\n"
            "ExitStatus=1\n"
        ) in body
        assert "systemctl show:" not in body
        assert "journalctl tail:\ntraceback line\n" in body
        assert seen == {"journal": ("septa-poller.service", invocation_id)}

    def test_body_requires_bucket(self, monkeypatch):
        monkeypatch.delenv("S3_BUCKET", raising=False)
        monkeypatch.setattr(notify_failure, "systemd_status", lambda unit: "")
        monkeypatch.setattr(notify_failure, "journal_tail", lambda unit, invocation_id=None: "")
        with pytest.raises(RuntimeError, match="S3_BUCKET is required"):
            notify_failure.build_body("septa-archiver.service")


class TestMain:
    def test_normalizes_unit_and_publishes(self, monkeypatch):
        published = []
        seen = {}

        def fake_status(unit):
            seen["status_unit"] = unit
            return "Result=exit-code"

        def fake_journal(unit, invocation_id=None):
            seen["journal_unit"] = unit
            return "journal line"

        monkeypatch.setenv("S3_BUCKET", "deviated-septa-prod")
        monkeypatch.setattr(notify_failure, "systemd_status", fake_status)
        monkeypatch.setattr(notify_failure, "journal_tail", fake_journal)
        monkeypatch.setattr(
            notify_failure.notify,
            "publish",
            lambda subject, body: published.append((subject, body)) or True,
        )

        assert notify_failure.main(["--unit", "septa-poller"]) == 0

        assert seen == {
            "status_unit": "septa-poller.service",
            "journal_unit": "septa-poller.service",
        }
        assert len(published) == 1
        assert published[0][0] == "[deviated-septa-prod] failure: septa-poller"
        assert "Unit: septa-poller.service" in published[0][1]
        assert "journal line" in published[0][1]
