#!/usr/bin/env python
"""Email a failure report for a systemd unit via SNS.

Invoked by the `septa-notify@.service` template from `OnFailure=`. Uses the
failed invocation's systemd `MONITOR_*` environment when available to scope
the result and journal, falling back to the unit's latest state for manual
invocation or older systemd. Then calls core.notify best-effort.
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

INGESTION_DIR = Path(__file__).resolve().parents[1]
if str(INGESTION_DIR) not in sys.path:
    sys.path.insert(0, str(INGESTION_DIR))

import core.config as config
import core.notify as notify

MAX_BODY_CHARS = 12000
JOURNAL_LINES = 60
COMMAND_TIMEOUT_SECONDS = 10


def normalize_unit(unit: str) -> str:
    """Accept a unit name with or without the .service suffix."""
    return unit if unit.endswith(".service") else f"{unit}.service"


def _env_value(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def monitor_invocation_id() -> str | None:
    return _env_value("MONITOR_INVOCATION_ID")


def monitor_status() -> str | None:
    result = _env_value("MONITOR_SERVICE_RESULT")
    if result is None:
        return None
    lines = [f"Result={result}"]
    exit_code = _env_value("MONITOR_EXIT_CODE")
    if exit_code is not None:
        lines.append(f"ExitCode={exit_code}")
    exit_status = _env_value("MONITOR_EXIT_STATUS")
    if exit_status is not None:
        lines.append(f"ExitStatus={exit_status}")
    return "\n".join(lines)


def _run_command(args: list[str]) -> str:
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=COMMAND_TIMEOUT_SECONDS,
            check=False,
        )
        return (result.stdout or "").strip()
    except Exception as e:
        return f"<{' '.join(args)} failed: {type(e).__name__}: {e}>"


def systemd_status(unit: str) -> str:
    args = ["systemctl", "show", unit]
    for prop in ("Result", "ExecMainStatus", "ActiveState", "SubState"):
        args.extend(["-p", prop])
    return _run_command(args)


def journal_tail(
    unit: str,
    invocation_id: str | None = None,
    lines: int = JOURNAL_LINES,
) -> str:
    if invocation_id:
        args = [
            "journalctl",
            "-n",
            str(lines),
            "--no-pager",
            f"INVOCATION_ID={invocation_id}",
            "+",
            f"_SYSTEMD_INVOCATION_ID={invocation_id}",
        ]
    else:
        args = ["journalctl", "-u", unit, "-n", str(lines), "--no-pager"]
    return _run_command(args)


def build_subject(unit_name: str) -> str:
    return f"[deviated-septa-{config.environment()}] failure: {unit_name}"


def build_body(unit: str) -> str:
    status = monitor_status()
    if status is None:
        status = systemd_status(unit)
        status_label = "systemctl show"
    else:
        status_label = "systemd result"

    invocation_id = monitor_invocation_id()
    journal = journal_tail(unit, invocation_id=invocation_id)
    invocation_line = ""
    if invocation_id:
        invocation_line = f"Invocation: {invocation_id}\n"

    body = (
        f"Host: {socket.gethostname()}\n"
        f"Time: {datetime.now(timezone.utc).isoformat()}\n"
        f"Bucket: {config.bucket()}\n"
        f"Unit: {unit}\n"
        f"{invocation_line}"
        f"{status_label}:\n{status or '(no output)'}\n\n"
        f"journalctl tail:\n{journal or '(no output)'}\n"
    )
    marker = "\n...[truncated]"
    if len(body) > MAX_BODY_CHARS:
        body = body[: MAX_BODY_CHARS - len(marker)] + marker
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Email a systemd unit failure report via SNS."
    )
    parser.add_argument("--unit", required=True, help="systemd unit name")
    args = parser.parse_args(argv)

    unit_name = args.unit
    unit = normalize_unit(args.unit)
    subject = build_subject(unit_name)
    body = build_body(unit)
    notify.publish(subject, body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
