"""Parquet archive writers for the eternal S3 ledger.

Layout (S3 `archive/`):
    archive/routes.parquet                  — consolidated append-only route registry
    archive/stops.parquet                   — consolidated append-only stop registry
    archive/observations/YYYY-MM-DD.parquet — raw observations, one file per service date

Observations carry the full store-row shape (route_id/stop_id/category baked in), so the raw
archive is self-sufficient for delay and needs only a registry join for display names.
The writer is source-agnostic: the poller's prune path and the Neon migration both call
`write_observations` with the same store-row tuples.

Registries are single consolidated, append-only files: rows are never deleted. A route/stop
is "valid" across a window [valid_from, valid_to] (valid_to NULL = open). valid_from is the
first service date the id is valid for; valid_to is the last service date it is valid for
(closed when it drops). Join: valid_from <= D AND (valid_to IS NULL OR D <= valid_to).
"""

from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

# Write/read chunk size for observations. Row groups bound decompressed memory
# during streaming reads/writes (a 1 GB Pi archives and restores date-by-date),
# so each archive is split into ~100K-row groups and streamed one at a time over
# S3 range reads.
OBSERVATION_BATCH_SIZE = 100_000

# Tuples come from ObservationsDB.export_day() in this exact column order.
OBSERVATION_COLUMNS = (
    "trip_id",
    "stop_sequence",
    "service_date",
    "route_id",
    "stop_id",
    "delay_seconds",
    "category",
    "vehicle_id",
    "predicted_time",
    "poll_timestamp",
)

OBSERVATION_SCHEMA = pa.schema(
    [
        ("trip_id", pa.string()),
        ("stop_sequence", pa.int64()),
        ("service_date", pa.string()),
        ("route_id", pa.string()),
        ("stop_id", pa.string()),
        ("delay_seconds", pa.int64()),
        ("category", pa.string()),
        ("vehicle_id", pa.string()),
        ("predicted_time", pa.int64()),
        ("poll_timestamp", pa.int64()),
    ]
)


def _observation_batch(cols) -> pa.RecordBatch:
    arrays = [
        pa.array(values, type=OBSERVATION_SCHEMA.field(i).type)
        for i, values in enumerate(cols)
    ]
    return pa.RecordBatch.from_arrays(arrays, schema=OBSERVATION_SCHEMA)


def write_observations(rows, observations_dir, as_of_poll=None) -> Path:
    """Write raw observation rows for one service date to parquet.

    `rows` is any iterable of tuples from ObservationsDB.iter_day/export_day
    (empty rows raise). Rows are consumed in bounded batches, so a large date
    never materializes as one Arrow table. `as_of_poll` (unix ts) is stored in
    the parquet footer metadata so callers can tell whether a later overwrite
    captured newer rows. Returns the written path, atomically (tmp + rename).
    """
    iterator = iter(rows)
    try:
        first = next(iterator)
    except StopIteration:
        raise ValueError("cannot write an empty observations archive") from None

    service_date = str(first[2])
    filename = f"{service_date}.parquet"
    d = Path(observations_dir)
    d.mkdir(parents=True, exist_ok=True)
    out = d / filename
    tmp = d / f".{filename}.tmp"
    schema = OBSERVATION_SCHEMA
    if as_of_poll is not None:
        schema = schema.with_metadata(
            {**(schema.metadata or {}), b"as_of_poll": str(int(as_of_poll)).encode()}
        )

    cols = [[] for _ in OBSERVATION_SCHEMA]
    for i, value in enumerate(first):
        cols[i].append(value)
    count = 1

    try:
        with pq.ParquetWriter(
            tmp, schema, compression="zstd", write_page_checksum=True
        ) as writer:
            for row in iterator:
                for i, value in enumerate(row):
                    cols[i].append(value)
                count += 1
                if count % OBSERVATION_BATCH_SIZE == 0:
                    writer.write_batch(
                        _observation_batch(cols),
                        row_group_size=OBSERVATION_BATCH_SIZE,
                    )
                    cols = [[] for _ in OBSERVATION_SCHEMA]
            if cols:
                writer.write_batch(
                    _observation_batch(cols),
                    row_group_size=OBSERVATION_BATCH_SIZE,
                )
        tmp.replace(out)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return out


def read_archive_as_of_poll(path, filesystem=None) -> int | None:
    """Last-archived max poll timestamp (footer metadata), or None if absent.

    Returns None when the object doesn't exist or has no as_of_poll metadata —
    callers treat that as "nothing archived yet."
    """
    try:
        pf = pq.ParquetFile(path, filesystem=filesystem)
    except Exception:
        return None
    raw = (pf.metadata.metadata or {}).get(b"as_of_poll")
    return int(raw) if raw is not None else None


def read_archive_meta(path, filesystem=None) -> tuple[int | None, int | None]:
    """(as_of_poll, num_rows) for an archive that exists.

    One footer read for both values. num_rows lets callers tell whether the
    store still holds a full day before re-archiving (a partial store must
    never overwrite a complete archive).

    Raises FileNotFoundError when the object does not exist (nothing archived
    yet) and propagates every other error, so callers can distinguish "no
    archive" from "archive present but its footer could not be read" and refuse
    to overwrite a possibly-complete archive on a transient S3 error.
    """
    pf = pq.ParquetFile(path, filesystem=filesystem)
    raw = (pf.metadata.metadata or {}).get(b"as_of_poll")
    return (int(raw) if raw is not None else None), pf.metadata.num_rows


# ---------------------------------------------------------------------------
# Registries (routes / stops) — consolidated append-only
# ---------------------------------------------------------------------------

ROUTE_REGISTRY_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("name", pa.string()),
        ("route_type", pa.int64()),
        ("valid_from", pa.string()),
        ("valid_to", pa.string()),
    ]
)

STOP_REGISTRY_SCHEMA = pa.schema(
    [
        ("id", pa.string()),
        ("name", pa.string()),
        ("stop_lat", pa.float64()),
        ("stop_lon", pa.float64()),
        ("valid_from", pa.string()),
        ("valid_to", pa.string()),
    ]
)


def write_routes_registry(routes, archive_dir) -> Path:
    """Write the consolidated append-only route registry.

    `routes` is a dict of {route_id: {"name": ..., "route_type": ...,
    "valid_from": ..., "valid_to": ...}} — the en-window fields are set by the
    caller (poller refresh or migration). Always writes a full snapshot of the
    registry (append new / carry existing rows, never delete). Returns path.
    """
    return _write_registry(routes, ROUTE_REGISTRY_SCHEMA, archive_dir, "routes.parquet")


def write_stops_registry(stops, archive_dir) -> Path:
    return _write_registry(stops, STOP_REGISTRY_SCHEMA, archive_dir, "stops.parquet")


def _calendar_start(data) -> str | None:
    """Earliest start_date across the static calendar, as YYYY-MM-DD or None."""
    starts = [
        v.get("start_date")
        for v in data.get("calendar", {}).values()
        if v.get("start_date")
    ]
    if not starts:
        return None
    earliest = min(starts)
    return f"{earliest[:4]}-{earliest[4:6]}-{earliest[6:8]}"


def build_registries(data, *, active_routes=None, existing_routes=None,
                     route_windows=None, existing_stops=None) -> tuple[dict, dict]:
    """Build consolidation-aware registry dicts from a static feed dict.

    Routes:
      - active ids (have scoped trips): open-ended (valid_to = NULL). valid_from
        is preserved from the existing ledger row, or the feed calendar start
        for new ids.
      - inactive feed ids with a `route_windows` entry {rid: (valid_from, valid_to)}:
        closed. valid_from falls back to the existing row's valid_from when the
        window's valid_from is None (poller refresh), or is set explicitly
        (migration — observation-derived MIN).
      - ids only in `existing_routes`: carried forward unchanged (never deleted,
        never reopened once closed).
    Stops: every feed stop open-ended (valid_from preserved from existing), plus
    existing rows carried forward. No stop drop-window logic yet (see Commit 6 §5).

    Returns (routes, stops) shaped for write_routes_registry/write_stops_registry.
    """
    valid_from = _calendar_start(data)
    routes_meta = data.get("routes", {})
    stops_meta = data.get("stops", {})
    active_routes = set(active_routes) if active_routes is not None else set(routes_meta)
    existing_routes = existing_routes or {}
    existing_stops = existing_stops or {}
    windows = route_windows or {}

    routes = {}
    for rid in active_routes & set(routes_meta):
        prev = existing_routes.get(rid, {})
        routes[rid] = {
            "name": routes_meta[rid].get("route_name", ""),
            "route_type": routes_meta[rid].get("route_type"),
            "valid_from": prev.get("valid_from", valid_from),
            "valid_to": None,
        }
    for rid, (win_from, win_to) in windows.items():
        if rid in routes:
            continue
        prev = existing_routes.get(rid, {})
        routes[rid] = {
            "name": routes_meta.get(rid, {}).get("route_name", ""),
            "route_type": routes_meta.get(rid, {}).get("route_type"),
            "valid_from": win_from or prev.get("valid_from", valid_from),
            "valid_to": win_to,
        }
    for rid, row in existing_routes.items():
        if rid not in routes:
            routes[rid] = dict(row)

    stops = {}
    for sid, v in stops_meta.items():
        prev = existing_stops.get(sid, {})
        stops[sid] = {
            "name": v.get("stop_name", ""),
            "stop_lat": v.get("stop_lat"),
            "stop_lon": v.get("stop_lon"),
            "valid_from": prev.get("valid_from", valid_from),
            "valid_to": None,
        }
    for sid, row in existing_stops.items():
        if sid not in stops:
            stops[sid] = dict(row)
    return routes, stops


def _write_registry(entries: dict, schema: pa.Schema, archive_dir: str, filename: str) -> Path:
    cols = {f.name: [] for f in schema}
    for _id, e in entries.items():
        cols["id"].append(str(_id))
        for field in schema:
            key = field.name
            if key == "id":
                continue
            cols[key].append(e.get(key))
    table = pa.table(cols, schema=schema)
    return _atomic_write(table, archive_dir, filename)


def _atomic_write(table: pa.Table, target_dir: str, filename: str) -> Path:
    d = Path(target_dir)
    d.mkdir(parents=True, exist_ok=True)
    out = d / filename
    tmp = d / f".{filename}.tmp"
    pq.write_table(
        table,
        tmp,
        compression="zstd",
        write_page_checksum=True,
    )
    tmp.replace(out)
    return out


def read_observation(path, filesystem=None) -> pa.Table:
    """Read a full observation archive as one Arrow table.

    `path` is a local file path when filesystem is None, else an S3 key.
    """
    if filesystem is None:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"no archive at {p}")
        return pq.read_table(p)
    return pq.read_table(path, filesystem=filesystem)


def read_registry(path, filesystem=None) -> dict[str, dict]:
    """Read a registry file into {id: {column: value}} (valid_to None or a date str).

    Used by the poller's static-refresh path to merge over the existing ledger
    instead of overwriting it (preserving closed drop windows).
    """
    table = read_observation(path, filesystem=filesystem)
    cols = table.column_names
    out: dict[str, dict] = {}
    for values in zip(*[table.column(c).to_pylist() for c in cols]):
        row = dict(zip(cols, values))
        out[row["id"]] = row
    return out


def stream_observation(path, filesystem=None):
    """Yield observation archives as RecordBatch chunks (bounded memory).

    Streams via iter_batches (one row group in flight at a time); `path` is a
    local file path when filesystem is None, else an S3 key.
    """
    parquet = pq.ParquetFile(path, filesystem=filesystem)
    yield from parquet.iter_batches(batch_size=OBSERVATION_BATCH_SIZE)
