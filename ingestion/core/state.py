"""SQLite-backed observations store + state.json.

The SQLite file is the live dedup store — one row per
(service_date, trip_id, stop_sequence), UPSERTed each poll so the latest
prediction wins. service_date leads the PK so date-scoped reads and deletes are
contiguous ranges instead of random lookups across the whole B-tree.
Per-route/per-stop totals are computed with GROUP BY on demand; the observed
rows are the only source of truth.

state.json holds just session metadata (service date + last poll time).
The daily/weekly/all-time rollup files and the parquet raw archive are
written by the storage phase, not here.
"""

import json
import pathlib
import sqlite3
import time
from datetime import datetime

from core.constants import (
    EARLY_TOLERANCE_SECONDS,
    LATE_TOLERANCE_SECONDS,
    PRUNE_DELETE_CHUNK,
    PRUNE_TXN_SECONDS,
)

DEFAULT_STATE = {"service_date": None, "last_poll_ts": None}

OBSERVATIONS_PK = ("service_date", "trip_id", "stop_sequence")

OBSERVATIONS_TABLE_SQL = """CREATE TABLE IF NOT EXISTS {name} (
    trip_id        text NOT NULL,
    stop_sequence  integer NOT NULL,
    service_date   text NOT NULL,
    route_id       text NOT NULL,
    stop_id        text NOT NULL,
    delay_seconds  integer NOT NULL,
    category       text NOT NULL,
    vehicle_id     text,
    predicted_time integer,
    poll_timestamp integer,
    PRIMARY KEY (service_date, trip_id, stop_sequence)
) WITHOUT ROWID;"""

OBSERVATION_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_observations_sd_route ON observations (service_date, route_id, delay_seconds);",
    "CREATE INDEX IF NOT EXISTS idx_observations_sd_stop ON observations (service_date, stop_id, delay_seconds);",
    "CREATE INDEX IF NOT EXISTS idx_observations_poll_ts ON observations (poll_timestamp);",
    # Covers service_date_stats (GROUP BY service_date, MAX(poll_timestamp)).
    "CREATE INDEX IF NOT EXISTS idx_observations_sd_poll ON observations (service_date, poll_timestamp);",
)

SCHEMA = (
    OBSERVATIONS_TABLE_SQL.format(name="observations")
    + """
-- Covering composites for the rollup GROUP BYs: rows are ordered by
-- service_date then entity, so SQLite groups incrementally (no temp b-tree),
-- and delay_seconds is included so COUNT/SUM run index-only. The hour rollup
-- keeps a plain poll_timestamp index (its result is small). The old
-- single-purpose indexes forced a temp b-tree over the whole window — drop
-- them here so existing stores self-migrate on the next open (no-ops after).
DROP INDEX IF EXISTS idx_observations_routes;
DROP INDEX IF EXISTS idx_observations_stops;
DROP INDEX IF EXISTS idx_observations_service_date;
"""
    + "\n".join(OBSERVATION_INDEX_SQL)
    + "\n"
)


def table_primary_key(conn, table: str = "observations") -> tuple[str, ...]:
    """Primary-key column names in key order, from PRAGMA table_info."""
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    keyed = sorted((row[5], row[1]) for row in rows if row[5])
    return tuple(name for _, name in keyed)


def _to_unix(dt) -> int | None:
    return int(dt.timestamp()) if dt else None


def to_iso_date(service_date) -> str:
    if isinstance(service_date, datetime):
        service_date = service_date.date()
    return service_date.isoformat() if hasattr(service_date, "isoformat") else str(service_date)


class ObservationsDB:
    """SQLite observations store — point UPSERTs + GROUP BY rollups."""

    def __init__(self, db_path):
        self.db_path = str(db_path)
        pathlib.Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.db_path, timeout=60)
        self.conn.execute("PRAGMA journal_mode=WAL")
        # NORMAL = WAL-safe, no fsync per commit (recent commits may be lost on a
        # hard power failure, but not corrupted) — much faster on the Pi's SD.
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        pk = table_primary_key(self.conn)
        if pk != OBSERVATIONS_PK:
            self.conn.close()
            raise RuntimeError(
                f"observations primary key is {pk}, expected {OBSERVATIONS_PK} — "
                "run ingestion/scripts/migrate_observations_pk.py offline first"
            )

    def close(self):
        self.conn.close()

    def upsert(self, rows: list[dict]) -> None:
        """Batch UPSERT observations — latest prediction wins per PK."""
        if not rows:
            return
        self.conn.executemany(
            "INSERT INTO observations (trip_id, stop_sequence, service_date, "
            "  route_id, stop_id, delay_seconds, category, vehicle_id, "
            "  predicted_time, poll_timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (service_date, trip_id, stop_sequence) DO UPDATE SET "
            "  route_id=excluded.route_id, "
            "  stop_id=excluded.stop_id, "
            "  delay_seconds=excluded.delay_seconds, "
            "  category=excluded.category, "
            "  vehicle_id=excluded.vehicle_id, "
            "  predicted_time=excluded.predicted_time, "
            "  poll_timestamp=excluded.poll_timestamp",
            [
                (
                    r["trip_id"],
                    r["stop_sequence"],
                    to_iso_date(r["service_date"]),
                    r["route_id"],
                    r["stop_id"],
                    r["delay_seconds"],
                    r["category"],
                    r.get("vehicle_id"),
                    _to_unix(r.get("predicted_time")),
                    _to_unix(r.get("poll_timestamp")),
                )
                for r in rows
            ],
        )
        self.conn.commit()

    def load_archive(self, rows: list[tuple]) -> None:
        """Bulk-insert archive-shaped rows (predicted_time/poll_timestamp int).

        `rows` are the OBSERVATION_COLUMNS tuples read from a parquet archive,
        where predicted_time/poll_timestamp are already unix ints — inserted
        verbatim (unlike upsert, which accepts datetimes). Used by restore to
        (re)build the store from the S3 ledger.
        """
        if not rows:
            return
        self.conn.executemany(
            "INSERT INTO observations (trip_id, stop_sequence, service_date, "
            "  route_id, stop_id, delay_seconds, category, vehicle_id, "
            "  predicted_time, poll_timestamp) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT (service_date, trip_id, stop_sequence) DO UPDATE SET "
            "  route_id=excluded.route_id, "
            "  stop_id=excluded.stop_id, "
            "  delay_seconds=excluded.delay_seconds, "
            "  category=excluded.category, "
            "  vehicle_id=excluded.vehicle_id, "
            "  predicted_time=excluded.predicted_time, "
            "  poll_timestamp=excluded.poll_timestamp",
            rows,
        )
        self.conn.commit()

    def count(self, service_date=None) -> int:
        if service_date is None:
            return self.conn.execute(
                "SELECT COUNT(*) FROM observations"
            ).fetchone()[0]
        return self.conn.execute(
            "SELECT COUNT(*) FROM observations WHERE service_date = ?",
            (to_iso_date(service_date),),
        ).fetchone()[0]

    def _rollup_by(self, column: str, service_date) -> dict[str, dict]:
        return self._rollup_by_filter(column, "service_date = ?", (to_iso_date(service_date),))

    def _rollup_by_filter(self, column: str, where: str, params) -> dict[str, dict]:
        rows = self.conn.execute(
            f"SELECT {column}, "
            "  COUNT(*), "
            "  SUM(delay_seconds), "
            f"  SUM(CASE WHEN delay_seconds < {EARLY_TOLERANCE_SECONDS} THEN 1 ELSE 0 END), "
            f"  SUM(CASE WHEN delay_seconds >= {EARLY_TOLERANCE_SECONDS} "
            f"           AND delay_seconds <= {LATE_TOLERANCE_SECONDS} THEN 1 ELSE 0 END), "
            f"  SUM(CASE WHEN delay_seconds > {LATE_TOLERANCE_SECONDS} THEN 1 ELSE 0 END) "
            "FROM observations "
            f"WHERE {where} "
            f"GROUP BY {column}",
            params,
        ).fetchall()

        totals = {}
        for key, total, delay_sum, early, on_time, late in rows:
            totals[key] = {
                "total_observations": total,
                "on_time_count": on_time,
                "early_count": early,
                "late_count": late,
                "delay_sum": delay_sum or 0,
            }
        return totals

    def rollup_routes(self, service_date) -> dict[str, dict]:
        """Per-route totals for a service date, keyed by route_id."""
        return self._rollup_by("route_id", service_date)

    def rollup_stops(self, service_date) -> dict[str, dict]:
        """Per-stop totals for a service date, keyed by stop_id."""
        return self._rollup_by("stop_id", service_date)

    def rollup_routes_since(self, unix_ts) -> dict[str, dict]:
        """Per-route totals for observations polled at/after unix_ts."""
        return self._rollup_by_filter("route_id", "poll_timestamp >= ?", (int(unix_ts),))

    def rollup_stops_since(self, unix_ts) -> dict[str, dict]:
        """Per-stop totals for observations polled at/after unix_ts."""
        return self._rollup_by_filter("stop_id", "poll_timestamp >= ?", (int(unix_ts),))

    def _rollup_by_dates(self, column: str, dates) -> dict[str, dict]:
        """Per-date rollups merged.

        A single `service_date = ?` is a covering index range scan with no temp
        b-tree (route_id/stop_id are ordered within the date), unlike a
        multi-date `service_date IN (...)` which forces a temp b-tree over the
        whole window.
        """
        out: dict[str, dict] = {}
        for d in dates:
            for key, totals in self._rollup_by(column, d).items():
                if key in out:
                    t = out[key]
                    for k in ("total_observations", "on_time_count",
                              "early_count", "late_count", "delay_sum"):
                        t[k] = t.get(k, 0) + totals.get(k, 0)
                else:
                    out[key] = dict(totals)
        return out

    def rollup_routes_for_dates(self, dates) -> dict[str, dict]:
        """Per-route totals over the given service dates (used by the week window)."""
        return self._rollup_by_dates("route_id", dates)

    def rollup_stops_for_dates(self, dates) -> dict[str, dict]:
        """Per-stop totals over the given service dates."""
        return self._rollup_by_dates("stop_id", dates)

    def service_date_stats(self) -> list[tuple[str, int]]:
        """(service_date, MAX(poll_timestamp)) per date, oldest first."""
        return self.conn.execute(
            "SELECT service_date, MAX(poll_timestamp) FROM observations "
            "GROUP BY service_date ORDER BY service_date"
        ).fetchall()

    def store_dates(self) -> list[str]:
        """Service dates present in the store, oldest first (no MAX lookup).

        Cheap enough for the hot path (build_current/main), unlike
        service_date_stats which scans the poll_timestamp index for per-date
        MAX values.
        """
        return [r[0] for r in self.conn.execute(
            "SELECT DISTINCT service_date FROM observations ORDER BY service_date"
        ).fetchall()]

    def last_service_date_for_routes(self, route_ids) -> dict[str, str]:
        """Newest service_date per route_id — closes dropped routes on static refresh."""
        route_ids = [r for r in route_ids if r]
        if not route_ids:
            return {}
        placeholders = ",".join("?" * len(route_ids))
        rows = self.conn.execute(
            f"SELECT route_id, MAX(service_date) FROM observations "
            f"WHERE route_id IN ({placeholders}) GROUP BY route_id",
            route_ids,
        ).fetchall()
        return {rid: service_date for rid, service_date in rows}

    def iter_day(self, service_date):
        """Stream full rows for a service date without materializing the day."""
        return self.conn.execute(
            "SELECT trip_id, stop_sequence, service_date, route_id, stop_id, "
            "  delay_seconds, category, vehicle_id, predicted_time, poll_timestamp "
            "FROM observations WHERE service_date = ?",
            (to_iso_date(service_date),),
        )

    def export_day(self, service_date) -> list[tuple]:
        """Full rows for a service date (kept for small callers/tests)."""
        return list(self.iter_day(service_date))

    def delete_service_date_batch(self, service_date, limit) -> int:
        """Delete up to `limit` rows for a service date; commit + return count.

        Select a bounded set of keys via the date-leading PK, then delete by PK.
        SQLite's `DELETE ... LIMIT` requires the optional
        SQLITE_ENABLE_UPDATE_DELETE_LIMIT compile flag (not in our build), and
        `IN (SELECT ... LIMIT)` scans the whole date per batch. One small
        committed transaction keeps the WAL bounded and releases the writer lock.
        """
        service_date = to_iso_date(service_date)
        keys = self.conn.execute(
            "SELECT trip_id, stop_sequence FROM observations "
            "WHERE service_date = ? LIMIT ?",
            (service_date, limit),
        ).fetchall()
        if not keys:
            return 0
        cur = self.conn.executemany(
            "DELETE FROM observations "
            "WHERE service_date = ? AND trip_id = ? AND stop_sequence = ?",
            [
                (service_date, trip_id, stop_sequence)
                for trip_id, stop_sequence in keys
            ],
        )
        self.conn.commit()
        return cur.rowcount

    def drain_service_date(
        self,
        service_date,
        batch_size=PRUNE_DELETE_CHUNK,
        pause_seconds=0.0,
        txn_seconds=PRUNE_TXN_SECONDS,
    ) -> int:
        """Delete every row for a service date in bounded committed batches.

        A full-day DELETE (~800K rows) writes a huge WAL that cannot checkpoint
        on a slow card. This drains the date in one call, committing each batch
        and yielding between them so the poller can take the writer lock.

        `batch_size` is the seed; each committed transaction is timed and the
        next batch halves/doubles toward `txn_seconds`, so the writer lock is
        not held much longer than that target regardless of host I/O speed.

        Returns the total number of rows deleted.
        """
        service_date = to_iso_date(service_date)
        deleted = 0
        batch = max(1, int(batch_size))
        while True:
            t0 = time.monotonic()
            n = self.delete_service_date_batch(service_date, batch)
            elapsed = time.monotonic() - t0
            deleted += n
            if n == 0:
                return deleted
            if txn_seconds and elapsed > 0:
                target = int(batch * txn_seconds / elapsed)
                target = max(max(1, batch // 2), min(batch * 2, target))
                batch = max(1, target)
            if pause_seconds:
                time.sleep(pause_seconds)


def load_state(state_dir) -> dict:
    path = pathlib.Path(state_dir) / "state.json"
    if not path.exists():
        return dict(DEFAULT_STATE)
    try:
        state = json.loads(path.read_text())
    except json.JSONDecodeError:
        return dict(DEFAULT_STATE)
    return {**DEFAULT_STATE, **state}


def save_state(state_dir, service_date, last_poll_ts) -> None:
    d = pathlib.Path(state_dir)
    d.mkdir(parents=True, exist_ok=True)
    state = {
        "service_date": to_iso_date(service_date) if service_date else None,
        "last_poll_ts": int(last_poll_ts) if last_poll_ts else None,
    }
    (d / "state.json").write_text(json.dumps(state))