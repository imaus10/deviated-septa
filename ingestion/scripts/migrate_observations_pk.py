#!/usr/bin/env python
"""One-time offline PK migration for the live observations store.

The old observations PK (trip_id, stop_sequence, service_date) scattered each
service date across the whole WITHOUT ROWID B-tree, so date-scoped reads and
deletes did ~800K random PK lookups. This copies the rows into a new table
ordered by (service_date, trip_id, stop_sequence), swaps it in, recreates the
indexes, runs PRAGMA integrity_check, and VACUUMs to reclaim the old table's
pages.

Run it offline (stop the poller/archiver timers first). The old table is left
untouched until the final swap transaction, so a crash or Ctrl-C before the
swap is safe to re-run; a second run after success reports already migrated.
A failed VACUUM leaves the migrated DB valid but uncompacted; the script warns
and prints the manual command. Apply is the default; use --dry-run to preview.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
import time
from pathlib import Path

INGESTION_DIR = Path(__file__).resolve().parents[1]
if str(INGESTION_DIR) not in sys.path:
    sys.path.insert(0, str(INGESTION_DIR))

from core.paths import STATE_DIR
from core.state import (
    OBSERVATION_INDEX_SQL,
    OBSERVATIONS_PK,
    OBSERVATIONS_TABLE_SQL,
    table_primary_key,
)

TABLE = "observations"
NEW_TABLE = "observations_new"
OLD_PK = ("trip_id", "stop_sequence", "service_date")
DEFAULT_BATCH_SIZE = 20_000
PROGRESS_EVERY = 500_000
COLUMNS = (
    "trip_id, stop_sequence, service_date, route_id, stop_id, "
    "delay_seconds, category, vehicle_id, predicted_time, poll_timestamp"
)
PLACEHOLDERS = ", ".join("?" * 10)


def log(message: str = "") -> None:
    print(message, flush=True)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Migrate observations PK to (service_date, trip_id, stop_sequence)."
    )
    parser.add_argument(
        "--db",
        default=str(STATE_DIR / "observations.db"),
        help="path to the SQLite observations DB (default: STATE_DIR/observations.db)",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=DEFAULT_BATCH_SIZE,
        help=f"rows per copy transaction (default: {DEFAULT_BATCH_SIZE:,})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="preview without writing anything",
    )
    return parser.parse_args(argv)


def _check_schema(conn, db_path) -> str:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (TABLE,)
    ).fetchone()
    if row is None:
        raise SystemExit(f"{db_path}: no {TABLE} table")
    if "WITHOUT ROWID" not in (row[0] or "").upper():
        raise SystemExit(f"{db_path}: {TABLE} is not WITHOUT ROWID — refusing")
    pk = table_primary_key(conn)
    if pk == OBSERVATIONS_PK:
        return "current"
    if pk == OLD_PK:
        return "old"
    raise SystemExit(f"{db_path}: unexpected {TABLE} primary key {pk} — refusing")


def _copy_rows(conn, total: int, batch_size: int) -> int:
    conn.execute(f"DROP TABLE IF EXISTS {NEW_TABLE}")
    conn.execute(OBSERVATIONS_TABLE_SQL.format(name=NEW_TABLE))
    copied = 0
    last = None
    next_log = 0
    while True:
        if last is None:
            rows = conn.execute(
                f"SELECT {COLUMNS} FROM {TABLE} "
                "ORDER BY trip_id, stop_sequence, service_date LIMIT ?",
                (batch_size,),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT {COLUMNS} FROM {TABLE} "
                "WHERE (trip_id, stop_sequence, service_date) > (?, ?, ?) "
                "ORDER BY trip_id, stop_sequence, service_date LIMIT ?",
                (*last, batch_size),
            ).fetchall()
        if not rows:
            break
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(
            f"INSERT INTO {NEW_TABLE} ({COLUMNS}) VALUES ({PLACEHOLDERS})",
            rows,
        )
        conn.commit()
        copied += len(rows)
        last = (rows[-1][0], rows[-1][1], rows[-1][2])
        if copied >= next_log:
            log(f"  copied {copied:,} / {total:,} rows")
            next_log = copied + PROGRESS_EVERY
    return copied


def _swap(conn, total: int) -> None:
    conn.execute("BEGIN IMMEDIATE")
    try:
        source_rows = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        new_rows = conn.execute(f"SELECT COUNT(*) FROM {NEW_TABLE}").fetchone()[0]
        if new_rows != source_rows or new_rows != total:
            raise SystemExit(
                f"row count mismatch before swap (source {source_rows:,}, "
                f"new {new_rows:,}, expected {total:,}) — old table left intact"
            )
        conn.execute(f"DROP TABLE {TABLE}")
        conn.execute(f"ALTER TABLE {NEW_TABLE} RENAME TO {TABLE}")
        for statement in OBSERVATION_INDEX_SQL:
            conn.execute(statement)
        result = [row[0] for row in conn.execute("PRAGMA integrity_check").fetchall()]
        if result != ["ok"]:
            raise SystemExit(
                f"integrity_check failed before commit: {result[:5]} — rolled back"
            )
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise


def _vacuum(conn, db_path: Path) -> None:
    log("Vacuuming database...")
    started = time.perf_counter()
    try:
        conn.execute("VACUUM")
        if conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal":
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
    except sqlite3.Error as e:
        if conn.in_transaction:
            conn.rollback()
        log(f"  VACUUM failed: {type(e).__name__}: {e}")
        log("  migration succeeded; DB is valid but uncompacted — run manually:")
        log(f"    sqlite3 {db_path} 'VACUUM;'")
        return
    log(
        f"  vacuumed in {time.perf_counter() - started:.1f}s "
        f"({db_path.stat().st_size / 1e6:.0f} MB)"
    )


def migrate(args) -> int:
    db_path = Path(args.db)
    if not db_path.exists():
        raise SystemExit(f"{db_path}: not found")
    if args.batch_size < 1:
        raise SystemExit("--batch-size must be >= 1")
    conn = sqlite3.connect(str(db_path), timeout=60, isolation_level=None)
    try:
        state = _check_schema(conn, db_path)
        total = conn.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0]
        log(f"database: {db_path}")
        log(f"observations primary key: {table_primary_key(conn)}")
        log(f"rows: {total:,}")
        if state == "current":
            if args.dry_run:
                log("Primary key is already current — nothing to do (dry run).")
                return 0
            conn.execute("BEGIN IMMEDIATE")
            for statement in OBSERVATION_INDEX_SQL:
                conn.execute(statement)
            conn.commit()
            log("Primary key is already current — indexes verified (skipping VACUUM).")
            return 0
        if args.dry_run:
            log(
                f"Would copy {total:,} rows to {NEW_TABLE} with primary key "
                f"{OBSERVATIONS_PK}, swap, recreate indexes, verify integrity, "
                "and VACUUM."
            )
            log("\nDry run only — nothing was written.")
            return 0
        log(f"\nCopying rows in {args.batch_size:,}-row batches...")
        copied = _copy_rows(conn, total, args.batch_size)
        if copied != total:
            raise SystemExit(
                f"copy row count mismatch: copied {copied:,}, expected {total:,} "
                "— old table left intact"
            )
        log("Swapping tables and recreating indexes...")
        _swap(conn, total)
        log(f"\nMigrated {total:,} rows to primary key {OBSERVATIONS_PK}.")
        _vacuum(conn, db_path)
        return 0
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv or sys.argv[1:])
    return migrate(args)


if __name__ == "__main__":
    raise SystemExit(main())
