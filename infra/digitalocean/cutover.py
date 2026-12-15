#!/usr/bin/env python3
"""Deviated SEPTA Pi -> DigitalOcean cutover.

Run from your laptop. This script stops the Pi poller, snapshots the live
SQLite store, streams it to the droplet, verifies it, installs it, runs one
manual poll + archiver, and activates the droplet timers.

Expected of the operator:
  * Run from a machine with SSH access to both hosts.
  * PI_HOST defaults to austinblanton@plant1.local; override if needed.
  * PI_REPO defaults to /home/austinblanton/Desktop/deviated-septa.
  * The Pi user must have passwordless sudo; the script stops/disables cron.
  * DO_HOST must be root@<droplet-ip>; root SSH is key-only.
  * The droplet must already be provisioned and running a release:
      - /opt/septa/current/ingestion/.venv/bin/python exists
      - /etc/septa/septa.env has S3_BUCKET and S3 credentials
      - the poller/archiver timers are installed but NOT enabled or active
  * The Pi's old poller writes daily/ and all-baseline.json inline; this
    script copies them when present. It never copies static.db, state/archive,
    .env, or WAL/SHM sidecars.
  * Stopping cron also stops the Pi wifi watchdog and OS run-parts cron jobs.
    User/systemd timers (timelapse, sunrise/sunset, etc.) are NOT touched.
  * Once stopped, the Pi cron stays stopped and disabled on success or
    failure. Preflight failures leave the Pi running. On failure the droplet
    timers stay off. The Pi state is never deleted. Success prints rollback
    commands; failure prints preserved paths and the Pi restart command.
  * Use --force only to replace a non-empty droplet state; the old state is
    moved to /var/lib/septa/state.pre-cutover.<timestamp>.
  * Do not run ingestion/scripts/restore_state.py after this cutover.
  * --dry-run runs preflight only; nothing is stopped, copied, or activated.

The script is intentionally fail-closed: it does not restart the Pi
automatically after a failure.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path


SSH_OPTS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=15",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
]

DO_ROOT = "/var/lib/septa"
DO_STATE = f"{DO_ROOT}/state"
DO_DATA = f"{DO_ROOT}/data"
DO_ACTIVATE = "/usr/local/sbin/septa-activate"
DISABLE_TIMERS = "systemctl disable --now septa-poller.timer septa-archiver.timer"
PATH_RE = re.compile(r"^/[A-Za-z0-9._/-]+$")


class CutoverError(Exception):
    pass


def log(message: str) -> None:
    print(f"[cutover] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[cutover] warning: {message}", file=sys.stderr, flush=True)


def q(value: str) -> str:
    return shlex.quote(value)


def shell_join(parts: list[str]) -> str:
    return " ".join(q(part) for part in parts)


def run(cmd, *, check=True, capture=False, input_text=None):
    try:
        return subprocess.run(
            cmd,
            check=check,
            text=True,
            capture_output=capture,
            input=input_text,
        )
    except subprocess.CalledProcessError as exc:
        cmd_text = exc.cmd if isinstance(exc.cmd, str) else shell_join([str(x) for x in exc.cmd])
        detail = "\n".join(part.strip() for part in (exc.stdout, exc.stderr) if part and part.strip())
        message = f"command failed ({exc.returncode}): {cmd_text}"
        if detail:
            message = f"{message}\n{detail}"
        raise CutoverError(message) from exc


PI_PREFLIGHT = r"""set -euo pipefail
PI_STATE="$1"
PI_DATA="$2"
test -d "$PI_STATE"
test -w "$PI_STATE"
test -f "$PI_STATE/observations.db"
test -f "$PI_STATE/state.json"
test -d "$PI_DATA"
command -v python3 >/dev/null
python3 -c 'import sqlite3'
command -v gzip >/dev/null
command -v tar >/dev/null
command -v pgrep >/dev/null
command -v mktemp >/dev/null
sudo -n true
systemctl cat cron.service >/dev/null
"""


PI_PROCESS_CHECK = r"""set -euo pipefail
running=""
if pgrep -f 'poller[.]main' >/dev/null 2>&1; then
  running="$running poller"
fi
if pgrep -f 'wifi-watchdog[.]sh' >/dev/null 2>&1; then
  running="$running watchdog"
fi
if [ -n "$running" ]; then
  echo "${running# }"
else
  echo idle
fi
"""


SNAPSHOT_PY = r"""import json
import os
import sqlite3
import sys

src_path, dst_path, manifest_path = sys.argv[1:]

src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True)
dst = sqlite3.connect(dst_path)
try:
    src.backup(dst)
finally:
    dst.close()
    src.close()

con = sqlite3.connect(dst_path)
try:
    quick = con.execute("PRAGMA quick_check").fetchone()[0]
    rows = con.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    dates = [r[0] for r in con.execute(
        "SELECT DISTINCT service_date FROM observations ORDER BY service_date"
    )]
    per_date = dict(con.execute(
        "SELECT service_date, COUNT(*) FROM observations "
        "GROUP BY service_date ORDER BY service_date"
    ))
finally:
    con.close()

if quick != "ok":
    raise SystemExit(f"snapshot quick_check failed: {quick}")
if rows <= 0:
    raise SystemExit("snapshot contains no observations")

manifest = {
    "quick_check": quick,
    "rows": rows,
    "min_date": dates[0] if dates else None,
    "max_date": dates[-1] if dates else None,
    "dates": per_date,
    "db_bytes": os.path.getsize(dst_path),
}
with open(manifest_path, "w", encoding="utf-8") as f:
    json.dump(manifest, f, sort_keys=True)
print(f"snapshot rows={rows} dates={len(dates)}")
"""


MANIFEST_PY = r"""import json
import os
import sqlite3
import sys

db_path, manifest_path = sys.argv[1:]

con = sqlite3.connect(db_path)
try:
    quick = con.execute("PRAGMA quick_check").fetchone()[0]
    rows = con.execute("SELECT COUNT(*) FROM observations").fetchone()[0]
    dates = [r[0] for r in con.execute(
        "SELECT DISTINCT service_date FROM observations ORDER BY service_date"
    )]
    per_date = dict(con.execute(
        "SELECT service_date, COUNT(*) FROM observations "
        "GROUP BY service_date ORDER BY service_date"
    ))
finally:
    con.close()

if quick != "ok":
    raise SystemExit(f"snapshot quick_check failed: {quick}")

manifest = {
    "quick_check": quick,
    "rows": rows,
    "min_date": dates[0] if dates else None,
    "max_date": dates[-1] if dates else None,
    "dates": per_date,
    "db_bytes": os.path.getsize(db_path),
}
with open(manifest_path, "w", encoding="utf-8") as f:
    json.dump(manifest, f, sort_keys=True)
print(f"snapshot rows={rows} dates={len(dates)}")
"""


STATE_VALIDATE_PY = r"""import json
import sys
from pathlib import Path

root = Path(sys.argv[1])

state = json.loads((root / "state.json").read_text(encoding="utf-8"))
if not isinstance(state, dict):
    raise SystemExit("state.json is not an object")

baseline = root / "all-baseline.json"
if baseline.exists():
    data = json.loads(baseline.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise SystemExit("all-baseline.json is not an object")

daily = root / "daily"
if daily.is_dir():
    for path in sorted(daily.glob("*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise SystemExit(f"{path.name} is not an object")
"""


DO_PREFLIGHT = r"""set -euo pipefail
test -d /var/lib/septa
test -x /opt/septa/current/ingestion/.venv/bin/python
test -r /etc/septa/septa.env
test -x /usr/local/sbin/septa-activate
for cmd in aws timeout unzip tar gzip python3; do
  command -v "$cmd" >/dev/null
done
for unit in \
  septa-poller.timer \
  septa-archiver.timer \
  septa-poller.service \
  septa-archiver.service
do
  systemctl cat "$unit" >/dev/null
  if systemctl is-active --quiet "$unit"; then
    echo "error: $unit is active" >&2
    exit 1
  fi
done
for unit in septa-poller.timer septa-archiver.timer; do
  if systemctl is-enabled --quiet "$unit"; then
    echo "error: $unit is enabled" >&2
    exit 1
  fi
done
"""


DO_STATE_STATUS = r"""set -euo pipefail
if [[ -e /var/lib/septa/state/observations.db ]]; then
  echo db
elif [[ -d /var/lib/septa/state ]] && [[ -n "$(ls -A /var/lib/septa/state)" ]]; then
  echo nonempty
else
  echo empty
fi
"""


S3_PREFLIGHT = r"""set -euo pipefail
set -a
. /etc/septa/septa.env
set +a
: "${S3_BUCKET:?S3_BUCKET missing}"
: "${S3_ACCESS_KEY_ID:?S3_ACCESS_KEY_ID missing}"
: "${S3_SECRET_ACCESS_KEY:?S3_SECRET_ACCESS_KEY missing}"
export AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY_ID"
export AWS_SECRET_ACCESS_KEY="$S3_SECRET_ACCESS_KEY"
export AWS_DEFAULT_REGION="${S3_REGION:-us-east-1}"
aws s3api head-object --bucket "$S3_BUCKET" --key public/current.json >/dev/null
"""


INSTALL_SH = r"""set -euo pipefail
DO_STAGE="$1"
DO_BACKUP="$2"
DO_STATE_STATUS="$3"

if [[ "$DO_STATE_STATUS" != "empty" ]]; then
  if [[ -e "$DO_BACKUP" ]]; then
    echo "error: backup path exists: $DO_BACKUP" >&2
    exit 1
  fi
  mv /var/lib/septa/state "$DO_BACKUP"
fi

install -d -m 0755 /var/lib/septa/state /var/lib/septa/data

rm -f \
  /var/lib/septa/state/observations.db \
  /var/lib/septa/state/observations.db-wal \
  /var/lib/septa/state/observations.db-shm

install -m 0644 "$DO_STAGE/observations.db" /var/lib/septa/state/observations.db
install -m 0644 "$DO_STAGE/state/state.json" /var/lib/septa/state/state.json

if [[ -f "$DO_STAGE/state/all-baseline.json" ]]; then
  install -m 0644 "$DO_STAGE/state/all-baseline.json" /var/lib/septa/state/all-baseline.json
fi

if [[ -d "$DO_STAGE/state/daily" ]]; then
  rm -rf /var/lib/septa/state/daily
  cp -a "$DO_STAGE/state/daily" /var/lib/septa/state/daily
fi

if [[ -f "$DO_STAGE/data/latest.zip" ]]; then
  install -m 0644 "$DO_STAGE/data/latest.zip" /var/lib/septa/data/latest.zip
fi
if [[ -f "$DO_STAGE/data/freshness.txt" ]]; then
  install -m 0644 "$DO_STAGE/data/freshness.txt" /var/lib/septa/data/freshness.txt
fi

chown -R root:root /var/lib/septa/state /var/lib/septa/data
find /var/lib/septa/state /var/lib/septa/data -type d -exec chmod 0755 {} +
find /var/lib/septa/state /var/lib/septa/data -type f -exec chmod 0644 {} +
"""


POLL_SH = r"""set -euo pipefail
set -a
. /etc/septa/septa.env
set +a
export SEPTA_DATA_DIR=/var/lib/septa/data
export SEPTA_STATE_DIR=/var/lib/septa/state
export PYTHONUNBUFFERED=1
cd /opt/septa/current/ingestion
timeout 420 .venv/bin/python -m poller
"""


ARCHIVER_SH = r"""set -euo pipefail
set -a
. /etc/septa/septa.env
set +a
export SEPTA_DATA_DIR=/var/lib/septa/data
export SEPTA_STATE_DIR=/var/lib/septa/state
export PYTHONUNBUFFERED=1
cd /opt/septa/current/ingestion
timeout 1800 .venv/bin/python -m archiver
"""


CURRENT_PY = r"""import json
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

path, max_date = sys.argv[1], sys.argv[2]

with open(path, encoding="utf-8") as f:
    data = json.load(f)

updated = data.get("updated_at")
current_sd = data.get("current_service_date")
if not isinstance(updated, str) or not updated:
    raise SystemExit("current.json missing updated_at")
if not isinstance(current_sd, str) or not current_sd:
    raise SystemExit("current.json missing current_service_date")

dt = datetime.fromisoformat(updated.replace("Z", "+00:00"))
if dt.tzinfo is None:
    dt = dt.replace(tzinfo=ZoneInfo("America/New_York"))
age = (datetime.now(timezone.utc) - dt.astimezone(timezone.utc)).total_seconds()
if age > 900 or age < -300:
    raise SystemExit(f"current.json is not fresh (age={age:.0f}s)")
if current_sd < max_date:
    raise SystemExit(
        f"current_service_date {current_sd} is older than snapshot max {max_date}"
    )

print(f"current.json ok: service_date={current_sd} age={age:.0f}s")
"""


S3_HEAD_SH = r"""set -euo pipefail
set -a
. /etc/septa/septa.env
set +a
export AWS_ACCESS_KEY_ID="$S3_ACCESS_KEY_ID"
export AWS_SECRET_ACCESS_KEY="$S3_SECRET_ACCESS_KEY"
export AWS_DEFAULT_REGION="${S3_REGION:-us-east-1}"
aws s3api head-object \
  --bucket "$S3_BUCKET" \
  --key public/current.json \
  --query LastModified \
  --output text
"""


ACTIVATE_CHECK_SH = r"""set -euo pipefail
systemctl is-active --quiet septa-poller.timer
systemctl is-active --quiet septa-archiver.timer
"""


class Cutover:
    def __init__(self, args: argparse.Namespace):
        self.force = args.force
        self.dry_run = args.dry_run

        self.pi_host = os.environ.get("PI_HOST", "austinblanton@plant1.local")
        self.pi_repo = os.environ.get(
            "PI_REPO", "/home/austinblanton/Desktop/deviated-septa"
        ).rstrip("/")
        self.pi_state = f"{self.pi_repo}/ingestion/state"
        self.pi_data = f"{self.pi_repo}/ingestion/data"
        self.do_host = os.environ.get("DO_HOST", "")

        self.pi_has_baseline = False
        self.pi_has_daily = False
        self.pi_has_latest = False
        self.pi_has_freshness = False
        self.pi_db_kb = 0
        self.do_state_status = ""

        self.work_dir = Path(tempfile.mkdtemp(prefix="septa-cutover."))
        self.pi_tmp = ""
        self.do_stage = ""
        self.do_backup = ""
        self.pi_stopped = False
        self.activated = False
        self.success = False

    def ssh(self, host: str, command: str, *, check=True, capture=False):
        return run(["ssh", *SSH_OPTS, host, command], check=check, capture=capture)

    def ssh_stdin(
        self,
        host: str,
        command: str,
        script: str,
        *,
        check=True,
        capture=False,
    ):
        return run(
            ["ssh", *SSH_OPTS, host, command],
            check=check,
            capture=capture,
            input_text=script,
        )

    def remote_exists(self, host: str, path: str, test: str = "-e") -> bool:
        result = self.ssh(host, f"test {test} {q(path)}", check=False)
        return result.returncode == 0

    def run_pipeline(self, producer: str, consumer: str) -> None:
        left = shell_join(["ssh", *SSH_OPTS, self.pi_host, producer])
        right = shell_join(["ssh", *SSH_OPTS, self.do_host, consumer])
        run(["bash", "-o", "pipefail", "-c", f"{left} | {right}"])

    def preflight(self) -> None:
        for name in ("ssh", "bash", "python3"):
            if shutil.which(name) is None:
                raise CutoverError(f"missing local command: {name}")

        if not self.do_host:
            raise CutoverError(
                "DO_HOST is required, e.g. DO_HOST=root@203.0.113.10"
            )
        if not self.do_host.startswith("root@"):
            raise CutoverError("DO_HOST must be root@<droplet-ip>")
        if any(ch.isspace() for ch in self.pi_host) or any(
            ch.isspace() for ch in self.do_host
        ):
            raise CutoverError("PI_HOST and DO_HOST must not contain whitespace")
        if not PATH_RE.fullmatch(self.pi_repo):
            raise CutoverError(f"unsupported PI_REPO path: {self.pi_repo}")

        log(f"preflight: checking Pi {self.pi_host}")
        self.ssh_stdin(
            self.pi_host,
            f"bash -s -- {q(self.pi_state)} {q(self.pi_data)}",
            PI_PREFLIGHT,
            capture=True,
        )

        self.pi_has_baseline = self.remote_exists(
            self.pi_host, f"{self.pi_state}/all-baseline.json", "-f"
        )
        if not self.pi_has_baseline:
            warn("Pi has no all-baseline.json; all-time history may be incomplete")

        self.pi_has_daily = self.remote_exists(
            self.pi_host, f"{self.pi_state}/daily", "-d"
        )
        if not self.pi_has_daily:
            warn("Pi has no state/daily/; the droplet archiver will rebuild dailies")

        self.pi_has_latest = self.remote_exists(
            self.pi_host, f"{self.pi_data}/latest.zip", "-f"
        )
        self.pi_has_freshness = self.remote_exists(
            self.pi_host, f"{self.pi_data}/freshness.txt", "-f"
        )

        db_path = f"{self.pi_state}/observations.db"
        wal_path = f"{db_path}-wal"
        result = self.ssh(
            self.pi_host,
            f"du -sk {q(db_path)} {q(wal_path)} 2>/dev/null "
            "| awk '{s+=$1} END {print s+0}'",
            capture=True,
        )
        try:
            self.pi_db_kb = int(result.stdout.strip())
        except ValueError as exc:
            raise CutoverError("could not measure Pi observations.db") from exc
        if self.pi_db_kb <= 0:
            raise CutoverError("Pi observations.db is empty")

        result = self.ssh(
            self.pi_host,
            f"df -Pk {q(self.pi_state)} | awk 'NR==2 {{print $4}}'",
            capture=True,
        )
        try:
            pi_avail_kb = int(result.stdout.strip())
        except ValueError as exc:
            raise CutoverError("could not read Pi free space") from exc
        if pi_avail_kb <= self.pi_db_kb + 262144:
            raise CutoverError("not enough free space on Pi for a snapshot")

        log(f"preflight: checking droplet {self.do_host}")
        self.ssh_stdin(self.do_host, "bash -s", DO_PREFLIGHT, capture=True)

        result = self.ssh_stdin(
            self.do_host, "bash -s", DO_STATE_STATUS, capture=True
        )
        self.do_state_status = result.stdout.strip()
        if self.do_state_status not in ("empty", "db", "nonempty"):
            raise CutoverError("could not inspect droplet state")
        if self.do_state_status != "empty" and not self.force:
            raise CutoverError(
                "droplet state is not empty; rerun with --force to replace it"
            )

        result = self.ssh(
            self.do_host,
            f"du -sk {q(DO_STATE)} 2>/dev/null | awk '{{print $1+0}}'",
            capture=True,
        )
        try:
            do_state_kb = int(result.stdout.strip())
        except ValueError:
            do_state_kb = 0

        result = self.ssh(
            self.do_host,
            f"df -Pk {q(DO_ROOT)} | awk 'NR==2 {{print $4}}'",
            capture=True,
        )
        try:
            do_avail_kb = int(result.stdout.strip())
        except ValueError as exc:
            raise CutoverError("could not read droplet free space") from exc
        if do_avail_kb <= self.pi_db_kb * 3 + do_state_kb + 524288:
            raise CutoverError(
                "not enough free space on droplet for staging, install, and old state"
            )

        self.ssh_stdin(self.do_host, "bash -s", S3_PREFLIGHT, capture=True)

        log(
            f"preflight: ok (Pi db={self.pi_db_kb}KB, "
            f"droplet state={self.do_state_status})"
        )

    def stop_pi(self) -> None:
        log("stopping Pi cron")
        self.ssh(self.pi_host, "sudo -n systemctl stop cron.service")
        self.pi_stopped = True

        log("disabling Pi cron")
        self.ssh(self.pi_host, "sudo -n systemctl disable cron.service")

        log("waiting for in-flight Pi poller and wifi watchdog to exit")
        deadline = time.monotonic() + 420
        while True:
            result = self.ssh_stdin(
                self.pi_host, "bash -s", PI_PROCESS_CHECK, capture=True
            )
            state = result.stdout.strip()
            if state == "idle":
                break
            if time.monotonic() >= deadline:
                raise CutoverError(
                    f"Pi still running ({state}) after 420s; cron is stopped. "
                    "Inspect the Pi, then rerun."
                )
            log(f"waiting for: {state}")
            time.sleep(5)

    def create_snapshot(self) -> None:
        log("creating Pi SQLite snapshot")
        result = self.ssh(
            self.pi_host,
            f"mktemp -d {q(self.pi_state + '/.cutover.XXXXXX')}",
            capture=True,
        )
        self.pi_tmp = result.stdout.strip()
        if not PATH_RE.fullmatch(self.pi_tmp):
            raise CutoverError(f"unsupported Pi temp path: {self.pi_tmp}")

        src_path = f"{self.pi_state}/observations.db"
        dst_path = f"{self.pi_tmp}/observations.db"
        manifest_path = f"{self.pi_tmp}/manifest.json"
        result = self.ssh_stdin(
            self.pi_host,
            f"python3 - {q(src_path)} {q(dst_path)} {q(manifest_path)}",
            SNAPSHOT_PY,
            capture=True,
        )
        if result.stdout.strip():
            log(result.stdout.strip())

        manifest = self.ssh(
            self.pi_host, f"cat -- {q(manifest_path)}", capture=True
        )
        (self.work_dir / "pi-manifest.json").write_text(
            manifest.stdout, encoding="utf-8"
        )

    def transfer_state(self) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
        self.do_stage = f"{DO_ROOT}/cutover.{stamp}.{os.getpid()}"
        log(f"preparing droplet staging at {self.do_stage}")
        self.ssh(
            self.do_host,
            "install -d -m 0700 "
            f"{q(self.do_stage)} {q(self.do_stage + '/state')} "
            f"{q(self.do_stage + '/data')}",
        )

        log("streaming observations snapshot")
        self.run_pipeline(
            f"gzip -1 -c {q(self.pi_tmp + '/observations.db')}",
            f"gzip -d > {q(self.do_stage + '/observations.db')}",
        )

        state_items = ["state.json"]
        if self.pi_has_baseline:
            state_items.append("all-baseline.json")
        if self.pi_has_daily:
            state_items.append("daily")

        log("streaming state metadata")
        self.run_pipeline(
            f"tar -C {q(self.pi_state)} -czf - "
            + " ".join(q(item) for item in state_items),
            f"tar -xzf - -C {q(self.do_stage + '/state')}",
        )

        data_items = []
        if self.pi_has_latest:
            data_items.append("latest.zip")
        if self.pi_has_freshness:
            data_items.append("freshness.txt")

        if data_items:
            log("streaming GTFS data")
            self.run_pipeline(
                f"tar -C {q(self.pi_data)} -czf - "
                + " ".join(q(item) for item in data_items),
                f"tar -xzf - -C {q(self.do_stage + '/data')}",
            )
        else:
            warn("Pi has no latest.zip/freshness.txt; the first poll will download GTFS")

    def verify_transfer(self) -> None:
        log("verifying droplet snapshot")
        db_path = f"{self.do_stage}/observations.db"
        manifest_path = f"{self.do_stage}/manifest.json"
        result = self.ssh_stdin(
            self.do_host,
            f"python3 - {q(db_path)} {q(manifest_path)}",
            MANIFEST_PY,
            capture=True,
        )
        if result.stdout.strip():
            log(result.stdout.strip())

        manifest = self.ssh(
            self.do_host, f"cat -- {q(manifest_path)}", capture=True
        )
        do_manifest_path = self.work_dir / "do-manifest.json"
        do_manifest_path.write_text(manifest.stdout, encoding="utf-8")

        pi_manifest = json.loads(
            (self.work_dir / "pi-manifest.json").read_text(encoding="utf-8")
        )
        do_manifest = json.loads(do_manifest_path.read_text(encoding="utf-8"))

        if pi_manifest.get("quick_check") != "ok" or do_manifest.get("quick_check") != "ok":
            raise CutoverError("quick_check is not ok")
        if pi_manifest.get("rows", 0) <= 0:
            raise CutoverError("Pi snapshot is empty")
        for key in ("quick_check", "rows", "min_date", "max_date", "dates"):
            if pi_manifest.get(key) != do_manifest.get(key):
                raise CutoverError(
                    f"manifest mismatch for {key}: "
                    f"{pi_manifest.get(key)!r} != {do_manifest.get(key)!r}"
                )
        log(
            f"manifest verified: rows={pi_manifest['rows']} "
            f"dates={pi_manifest.get('min_date')}..{pi_manifest.get('max_date')}"
        )

        self.ssh_stdin(
            self.do_host,
            f"python3 - {q(self.do_stage + '/state')}",
            STATE_VALIDATE_PY,
            capture=True,
        )

        if self.remote_exists(
            self.do_host, f"{self.do_stage}/data/latest.zip", "-f"
        ):
            self.ssh(
                self.do_host,
                f"unzip -t {q(self.do_stage + '/data/latest.zip')}",
                capture=True,
            )

    def install_state(self) -> None:
        log("rechecking droplet timers")
        self.ssh_stdin(self.do_host, "bash -s", DO_PREFLIGHT, capture=True)

        if self.do_state_status != "empty":
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
            self.do_backup = f"{DO_ROOT}/state.pre-cutover.{stamp}.{os.getpid()}"
            log(f"existing droplet state will be moved to {self.do_backup}")

        self.ssh_stdin(
            self.do_host,
            "bash -s -- "
            f"{q(self.do_stage)} {q(self.do_backup)} {q(self.do_state_status)}",
            INSTALL_SH,
        )
        log("droplet state installed")

    def smoke_test(self) -> None:
        log("running one manual poll on droplet")
        self.ssh_stdin(self.do_host, "bash -s", POLL_SH)

        log("running one manual archiver on droplet")
        self.ssh_stdin(self.do_host, "bash -s", ARCHIVER_SH)

        pi_manifest = json.loads(
            (self.work_dir / "pi-manifest.json").read_text(encoding="utf-8")
        )
        max_date = pi_manifest.get("max_date")
        if not max_date:
            raise CutoverError("Pi manifest has no max_date")

        log("checking droplet current.json")
        result = self.ssh_stdin(
            self.do_host,
            f"python3 - {q(DO_STATE + '/current.json')} {q(max_date)}",
            CURRENT_PY,
            capture=True,
        )
        if result.stdout.strip():
            log(result.stdout.strip())

        log("checking S3 public/current.json freshness")
        result = self.ssh_stdin(
            self.do_host, "bash -s", S3_HEAD_SH, capture=True
        )
        raw = result.stdout.strip().strip('"').replace("Z", "+00:00")
        if not raw:
            raise CutoverError("empty S3 LastModified")
        try:
            modified = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise CutoverError(f"invalid S3 LastModified: {raw!r}") from exc
        if modified.tzinfo is None:
            modified = modified.replace(tzinfo=timezone.utc)
        age = (
            datetime.now(timezone.utc) - modified.astimezone(timezone.utc)
        ).total_seconds()
        if age > 900 or age < -300:
            raise CutoverError(f"S3 current.json is not fresh (age={age:.0f}s)")
        log(f"S3 current.json ok: age={age:.0f}s")

    def activate(self) -> None:
        log("activating droplet timers")
        try:
            self.ssh(self.do_host, DO_ACTIVATE)
            self.ssh_stdin(self.do_host, "bash -s", ACTIVATE_CHECK_SH, capture=True)
        except Exception:
            self.disable_timers()
            raise
        self.activated = True

    def disable_timers(self) -> None:
        try:
            self.ssh(self.do_host, DISABLE_TIMERS, check=False, capture=True)
        except Exception:
            pass

    def summary(self) -> None:
        print(
            "\n"
            "Cutover complete.\n"
            "\n"
            f"Pi:      cron stopped and disabled; state left intact at {self.pi_state}\n"
            f"Droplet: {DO_STATE} installed from Pi snapshot; timers active\n"
            "S3:      public/current.json refreshed\n"
            "\n"
            "Rollback if needed:\n"
            f"  ssh {self.do_host} 'systemctl disable --now "
            "septa-poller.timer septa-archiver.timer'\n"
            f"  ssh {self.pi_host} 'sudo systemctl enable --now cron.service'\n",
            flush=True,
        )
        if self.do_backup:
            print(f"\nPrevious droplet state:\n  {self.do_backup}\n", flush=True)
        print(
            "\nDo not run ingestion/scripts/restore_state.py after this cutover.",
            flush=True,
        )

    def remove_pi_tmp(self) -> None:
        if not self.pi_tmp:
            return
        try:
            self.ssh(self.pi_host, f"rm -rf -- {q(self.pi_tmp)}", capture=True)
        except Exception as exc:
            warn(f"could not remove Pi temp {self.pi_tmp}: {exc}")
            return
        self.pi_tmp = ""

    def remove_do_stage(self) -> None:
        if not self.do_stage:
            return
        try:
            self.ssh(self.do_host, f"rm -rf -- {q(self.do_stage)}", capture=True)
        except Exception as exc:
            warn(f"could not remove droplet staging {self.do_stage}: {exc}")
            return
        self.do_stage = ""

    def cleanup_success(self) -> None:
        self.remove_pi_tmp()
        self.remove_do_stage()

    def cleanup(self, rc: int) -> None:
        self.remove_pi_tmp()
        if rc == 0 and self.success:
            self.remove_do_stage()

        shutil.rmtree(self.work_dir, ignore_errors=True)

        if rc != 0:
            if self.pi_stopped:
                state = "Pi cron was stopped"
            else:
                state = "Pi cron was not stopped"
            if self.activated:
                timers = "droplet timers were activated"
            else:
                timers = "droplet timers remain off"
            print(
                f"[cutover] failed (rc={rc}). {state}; {timers}.",
                file=sys.stderr,
                flush=True,
            )
            if self.do_stage:
                print(
                    f"[cutover] droplet staging preserved: {self.do_stage}",
                    file=sys.stderr,
                    flush=True,
                )
            if self.do_backup:
                print(
                    f"[cutover] previous droplet state: {self.do_backup}",
                    file=sys.stderr,
                    flush=True,
                )
            if self.pi_stopped:
                print(
                    "[cutover] to restart the Pi: "
                    f"ssh {self.pi_host} 'sudo systemctl enable --now cron.service'",
                    file=sys.stderr,
                    flush=True,
                )

    def run(self) -> None:
        self.preflight()

        if self.dry_run:
            log("dry run complete; nothing was stopped, copied, installed, or activated")
            return

        self.stop_pi()
        self.create_snapshot()
        self.transfer_state()
        self.verify_transfer()
        self.install_state()
        self.smoke_test()
        self.activate()

        self.success = True
        self.cleanup_success()
        self.summary()


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Cut the Pi poller over to the DigitalOcean droplet."
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace non-empty state on the droplet",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="run preflight only; change nothing",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv if argv is not None else sys.argv[1:])
    try:
        cutover = Cutover(args)
    except Exception as exc:
        print(f"[cutover] error: {exc}", file=sys.stderr)
        return 1

    rc = 0
    try:
        cutover.run()
    except KeyboardInterrupt:
        print("\n[cutover] interrupted", file=sys.stderr)
        rc = 130
    except Exception as exc:
        print(f"[cutover] error: {exc}", file=sys.stderr)
        rc = 1
    finally:
        cutover.cleanup(rc)

    return rc


if __name__ == "__main__":
    raise SystemExit(main())
