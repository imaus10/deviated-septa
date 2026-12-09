"""Hourly raw-archive + prune pass.

Archives every quiet, elapsed service date to S3 first, then folds/deletes
dates that have aged out of the 7-date store window. If any archive fails, the
prune is skipped so a raw ledger date is never deleted before it is durable.
"""

import sys
import time
from datetime import date, datetime, timedelta, timezone
from itertools import chain
from pathlib import Path

from dotenv import load_dotenv

import poller.archives as archives
import poller.s3 as s3
from poller.constants import (
    ARCHIVE_QUIET_WINDOW_MINUTES,
    PRUNE_DELETE_CHUNK,
)
from poller.rollup import prune_window, refresh_daily_chronicle, save_baseline
from poller.state import ObservationsDB, load_state

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / "state"

load_dotenv(ROOT.parent / ".env")


def _log_time(label, elapsed):
    print(f"  [{label}] {elapsed:.1f}s", flush=True)


def _archive_elapsed_dates(
    db, current_service_date, stats=None, quiet_since=None
) -> bool:
    """Archive every quiet elapsed store date; False if any archive fails.

    A date is eligible once it is older than the current service date and its
    store max poll is older than ARCHIVE_QUIET_WINDOW_MINUTES, so the overnight
    straggler tail is captured instead of freezing at the midnight switchover.
    Dates already archived through their max poll are skipped. A short archive
    is repaired even when its as_of_poll is current by comparing row counts.

    Overwriting stays fail-closed: an existing archive is only replaced when
    its footer read confirms the store is not mid-drain, and an unreadable
    footer aborts the pass before any prune.
    """
    quiet_since = (
        quiet_since
        if quiet_since is not None
        else int(time.time()) - ARCHIVE_QUIET_WINDOW_MINUTES * 60
    )
    obs_dir = STATE_DIR / "archive" / "observations"
    fs = None
    for service_date, max_poll in (stats or db.service_date_stats()):
        if service_date >= current_service_date or not max_poll:
            continue
        if max_poll > quiet_since:
            continue  # still being updated — stragglers may keep arriving
        key = f"archive/observations/{service_date}.parquet"
        if fs is None:
            fs = s3.filesystem()
        try:
            archived_poll, archived_rows = archives.read_archive_meta(
                s3.full_path(key), filesystem=fs
            )
        except FileNotFoundError:
            archived_poll, archived_rows = None, None
        except Exception as e:
            # Footer unreadable (S3/WiFi hiccup, corrupt object, ...). We cannot
            # tell whether the existing archive is complete, so abort before
            # pruning anything. Overwriting here is how 2026-09-08 lost rows.
            print(
                f"  [archive] {key} skipped: footer unreadable "
                f"({type(e).__name__}: {e}) — refusing to overwrite",
                flush=True,
            )
            return False
        store_count = db.count(service_date)
        if (
            archived_poll
            and max_poll <= archived_poll
            and (archived_rows is None or store_count <= archived_rows)
        ):
            continue  # already archived through this poll
        if archived_rows is not None and store_count < archived_rows:
            # The store no longer holds the full day (the date is mid-drain).
            # Re-archiving from the partial store would overwrite a complete
            # archive with fewer rows — refuse; the straggler driving this is
            # garbage for a week-old date and gets drained anyway.
            print(
                f"  [archive] {key} skipped: store {store_count:,} < archive "
                f"{archived_rows:,} rows (mid-drain)",
                flush=True,
            )
            continue
        rows = db.iter_day(service_date)
        first = next(rows, None)
        if first is None:
            continue
        path = archives.write_observations(
            chain((first,), rows), str(obs_dir), as_of_poll=max_poll
        )
        if not s3.upload(key, path):
            print(
                f"  [archive] {key} upload failed — skipping prune",
                flush=True,
            )
            return False
        path.unlink()
        print(f"  [archive] {key} uploaded (as_of_poll={max_poll})", flush=True)
    return True


def _first_aged_out_not_quiet(stats, current_service_date, quiet_since):
    """Return an aged-out date that is still updating, or None if all are safe."""
    window_low = date.fromisoformat(current_service_date) - timedelta(days=6)
    for service_date, max_poll in stats:
        if date.fromisoformat(service_date) >= window_low:
            continue
        if not max_poll or max_poll > quiet_since:
            return service_date
    return None


def main():
    t0 = time.perf_counter()
    print(f"[{datetime.now(timezone.utc).isoformat()}] starting archive pass", flush=True)

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    db = None
    try:
        db = ObservationsDB(STATE_DIR / "observations.db")
        store_dates = db.store_dates()
        if not store_dates:
            print("  no observations — nothing to archive", flush=True)
            return

        state_service_date = load_state(str(STATE_DIR)).get("service_date")
        current_service_date = max(
            d for d in (state_service_date, store_dates[-1]) if d
        )
        stats = db.service_date_stats()
        quiet_since = int(time.time()) - ARCHIVE_QUIET_WINDOW_MINUTES * 60
        print(f"  service date: {current_service_date}", flush=True)

        t = time.perf_counter()
        if not _archive_elapsed_dates(
            db, current_service_date, stats=stats, quiet_since=quiet_since
        ):
            print("  [archive] failed — skipping prune", flush=True)
            return
        _log_time("archive", time.perf_counter() - t)

        blocked = _first_aged_out_not_quiet(
            stats, current_service_date, quiet_since
        )
        if blocked:
            print(
                f"  [prune] {blocked} is still updating — skipping prune",
                flush=True,
            )
            return

        t = time.perf_counter()
        baseline, pruned = prune_window(
            db,
            str(STATE_DIR),
            current_service_date,
            stats=stats,
            delete_limit=PRUNE_DELETE_CHUNK,
        )
        if pruned:
            save_baseline(str(STATE_DIR), baseline)
            s3.upload("state/all-baseline.json", STATE_DIR / "all-baseline.json")
            print("  baseline rolled up for aged-out service dates", flush=True)
        _log_time("prune", time.perf_counter() - t)

        t = time.perf_counter()
        rewritten = refresh_daily_chronicle(
            db,
            str(STATE_DIR),
            current_service_date,
            stats=stats,
            folded_through=baseline.get("max_service_date"),
        )
        for service_date in rewritten:
            s3.upload(
                f"state/daily/{service_date}.json",
                STATE_DIR / "daily" / f"{service_date}.json",
            )
        _log_time("daily refresh", time.perf_counter() - t)
    finally:
        if db is not None:
            db.close()

    _log_time("total", time.perf_counter() - t0)
    print(f"[{datetime.now(timezone.utc).isoformat()}] archive pass complete", flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback

        traceback.print_exc()
        sys.exit(1)
