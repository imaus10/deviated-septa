# Migration Plan: Neon → Local Poller + S3 Archive

## Overview

Move off Neon PostgreSQL entirely. The Pi does all compute locally (SQLite file + in-memory
dicts). S3 stores the static JSON files the frontend reads, plus append-only registries and
raw observation archives as parquet. Frontend stays on GitHub Pages, served via CloudFront.

**Cost:** ~$6-8/month (S3 + Pi electricity) vs ~$50/month (Neon). Budget
`deviated-septa-monthly` already applied (~$20/mo cap).

---

## Architecture

```
SEPTA GTFS-RT ──→ Pi (cron every 1m)
SEPTA GTFS static ──→     │
                          ├── in-memory dicts (routes, trips, stops, stop_times, calendar)
                          ├── SQLite observations.db (7-service-date live window)
                          ├── Prune: fold aged-out dates into all-baseline, DELETEs rows
                          └── S3 PUT
                                public/current.json, public/geometries.json
                                state/all-baseline.json, state/daily/<sd>.json
                                archive/routes.parquet, archive/stops.parquet,
                                archive/observations/<sd>.parquet
                                │
                                ▼
                          S3 bucket + CloudFront (public/ readable; state/ + archive/ 403)
                                │
                                ▼
                          GitHub Pages frontend (fetches JSON)
```

No running DB service anywhere. SQLite is a single local file (`state/observations.db`),
indexed row lookups via Python's stdlib `sqlite3`. Parquet is the append-only raw archive
(S3-only).

**All aggregation is data-driven — no wall-clock or staleness constants.** Attribution is
schedule-based (`infer_service_date`/`scheduled_to_ts`; a late bus arriving 10min after 3am
still binds to the prior service date). `current_service_date`/`day` = newest service date in
the current feed poll (`max(present)`); fallbacks: newest store date, then eastern-today only
on empty store.

---

## S3 Bucket Structure

```
s3://deviated-septa/
  public/                     # ONLY CloudFront-readable prefix
    current.json              # 4-period rollup (~5.8 MB)
    geometries.json           # active-route polylines (~106 KB)
  state/                      # private rollups (CloudFront 403s)
    all-baseline.json         # folded accumulator (sum of pruned dates)
    daily/
      YYYY-MM-DD.json         # per-service-date totals chronicle (kept forever)
  archive/                    # private eternal ledger
    routes.parquet            # consolidated append-only route registry
    stops.parquet             # consolidated append-only stop registry
    observations/
      YYYY-MM-DD.parquet      # raw observations, one per service date
```

**Local disk stays bounded forever:** SQLite 7-date window + `state/daily/` 7 dates +
small fixed-size `state/all-baseline.json` + `state/geometries.json`. `archive/` is S3-only.
Wipe recovery = re-download `archive/` + rebuild via the restore script (recent granular
data loss until a deferred raw phase; tiny `all-baseline.json` recovers all-time totals).

**Keeping `state/daily/*` forever:** negligible size (few KB/date), the only granular
per-day totals source, and enables `rebuild_baseline_from_dailies` to recover/re-audit
`all-baseline`. Confirmed kept.

---

## Data Shape

### `public/current.json`

```json
{
  "updated_at":            "2026-08-28T12:00:00-04:00",
  "current_service_date":  "2026-08-28",
  "data_range":            {"min": "2026-07-21", "max": "2026-08-28"},
  "metadata": {
    "routes": {"12": {"route_name": "12", "route_type": 3}, ...},
    "stops":  {"12345": {"stop_name": "...", "stop_lat": 39.9, "stop_lon": -75.1}, ...}
  },
  "periods": {
    "hour": {"routes": {"12": {"total_observations": 5, "early_count": 0, "on_time_count": 3, "late_count": 2, "delay_sum": 120}}, "stops": {...}},
    "day":  {"routes": {...}, "stops": {...}},
    "week": {"routes": {...}, "stops": {...}},
    "all":  {"routes": {...}, "stops": {...}}
  }
}
```

- `periods.hour` = observations polled in the last 60 mins
- `periods.day` = `current_service_date` rollup
- `periods.week` = store query over last 7 service dates (archive-independent, no gaps)
- `periods.all` = `merge(baseline, store rollup of all store dates)`

Derived metrics computed in JS: `on_time_percentage` (from counts), `avg_delay_seconds`
(= `delay_sum / total_observations`).

### Data-range / continuity

`data_range.min` = min(store oldest, baseline min); `max` = current_sd. `day ≤ week ≤ all`
continuity holds; counts match (`hour == day` when all of today's rows share one poll ts).

---

## Pi Local State

### 1. SQLite: `state/observations.db` — the live observations store

One row per `(trip_id, stop_sequence, service_date)` — UPSERTed with the latest prediction
each poll (latest prediction wins per PK; intermediate polls are not retained — by design).

```sql
CREATE TABLE observations (
    trip_id          text NOT NULL,
    stop_sequence    integer NOT NULL,
    service_date     text NOT NULL,
    route_id         text NOT NULL,      -- denormalized at extraction time
    stop_id          text NOT NULL,      -- denormalized at extraction time
    delay_seconds    integer NOT NULL,   -- delay_seconds = predicted - scheduled, baked in
    category         text NOT NULL,      -- early | on_time | late (from delay_seconds)
    vehicle_id       text,
    predicted_time   integer,            -- unix ts
    poll_timestamp   integer,            -- unix ts
    PRIMARY KEY (trip_id, stop_sequence, service_date)
) WITHOUT ROWID;
CREATE INDEX idx_observations_routes ON observations (route_id, category);
CREATE INDEX idx_observations_stops ON observations (stop_id, category);
CREATE INDEX idx_observations_service_date ON observations (service_date);
CREATE INDEX idx_observations_poll_ts ON observations (poll_timestamp);
```

`route_id`/`stop_id`/`category` are known at extraction time and denormalized in. Rows only
need the 7-date window; older dates are folded into the baseline and deleted (see Prune).

### 2. `state/state.json` — session metadata (small)

```json
{ "service_date": "2026-08-28", "last_poll_ts": 1783374000 }
```

---

## Prune & baseline (fold-then-delete)

- Store keeps only current + 6 prior service dates (7-date window).
- `prune_window` folds older dates into the baseline (via `add_to_baseline`), then **deletes**
  the SQLite rows and the local `state/daily/<sd>.json`.
- A service date lives in exactly one of (store, baseline). Idempotent — a date is never
  double-counted, and flaky-GPS reappearance re-updates then re-folds.
- `all` = merge(baseline, store rollup of all store dates).

## Daily chronicle (`state/daily/<sd>.json`)

Archive of per-day totals, idempotently rewritten whenever the store advances past the
archive's `as_of_poll` (= MAX(poll_timestamp) for that date). Preserves per-day granularity
and lets `all-baseline` be rebuilt/re-audited from raw daily files.

---

## Reference registries: `archive/routes.parquet` + `archive/stops.parquet`

Separate, **single consolidated, append-only** parquet files (never delete rows). Each row
carries display metadata plus a validity window:

- `valid_from` = the first service date the id is present in a static feed (per that feed's
  `calendar.txt`).
- `valid_to` = NULL while open; set to the **last service date of the previous feed** when the
  id **drops** (absent from `trips.txt` within bus/trolley scope — `route_type IN (0,3,11)`).
- **No name-change handling** — renames are invisible; a row keeps its original name.
- Join resolves `valid_from <= D AND (valid_to IS NULL OR D <= valid_to)` for historical naming.

**Why presence is measured against `trips.txt`, not `routes.txt`:** SEPTA drops routes by
removing their trips while leaving the name row in `routes.txt`. All 10 verified dropped
routes (62, 78, 80, 106, 35, 47M, 89, D1_BUS, D2_BUS, NOR_BUS) persist in `routes.txt` but
have zero (or, for NOR_BUS, limited) trips in the current feed. Anchoring on `routes.txt`
would never close their windows.

**SEPTA keeps no public archive of past feeds** — only the current `gtfs_public.zip` at one
URL. The only historical record is the DB (which never deletes rows). This is why migration
windows are observation-derived (below), and why `archive/` makes us SEPTA's archive going
forward.

---

## Raw observation archive: `archive/observations/<sd>.parquet`

- Schema = store row shape: `trip_id, stop_sequence, service_date, route_id, stop_id,
  delay_seconds, category, vehicle_id, predicted_time, poll_timestamp`.
- Self-sufficient for delay: `delay_seconds` is baked in at poll time; `scheduled =
  predicted_time - delay_seconds` is recoverable if ever needed. No re-computation against
  any static; arrival_time changes in static are irrelevant.
- Names/types/coords come from joining `archive/routes.parquet` + `archive/stops.parquet` by
  valid window.

**SARAA NOTE — observation archive cadence (decision deferred):** the observation archive
may need to be written **every poll**, not only at prune/end-of-service-date, to guard against
catastrophic Pi failure wiping recent rows before they leave the SQLite window. Discuss and
decide before implementing; if written per-poll, the pruning/upload logic must not duplicate
rows across polls. Do not implement until this is settled.

**SARAA NOTE — archive trigger timing:** pruning (fold-then-delete) happens when a date ages
out of the 7-date window (~D+7), guaranteeing a final snapshot. The observation archive
append is tied to this prune (consistent with the `finalize`/`as_of_poll` flow). A
next-day (~D+1) trigger gives fresher archives at the cost of a tiny straggler risk — a
small change if preferred. These two notes are related and should be resolved together.

---

## Pi Poll Cycle

```
1. Load state/state.json → service_date
2. Load GTFS static from local zip → routes, trips, stops, stop_times, calendar
3. Check static freshness (HTTP HEAD → Last-Modified). If changed: download, parse,
   save locally, update archive/routes.parquet + archive/stops.parquet (append new,
   close dropped), then regenerate public/geometries.json
4. Fetch GTFS-RT protobuf
5. Extract observations, enrich with route/stop ids + category
6. UPSERT into observations.db (latest prediction wins per PK)
7. Compute present/store_dates/current_sd; prune_window (fold + delete) + refresh_daily_chronicle
8. build_current → state/current.json → upload public/current.json
   (upload state/all-baseline.json + state/daily/<sd>.json when they change)
9. Write state/state.json
```

Uploads are best-effort (warn, never crash the cycle) with one retry. `s3.py` uses
explicit credentials (`S3_ACCESS_KEY_ID`/`S3_SECRET_ACCESS_KEY`, region `us-east-1`) and
never touches the default credential chain. `public/current.json` upload sets
`Cache-Control: max-age=55, stale-while-revalidate=5`.

---

## Commit 1 — "Poller runs forever" (current working tree, refactor only)

Local data-driven pipeline only. No archives/geometries here — those move to Commit 2.

**In the working tree (verified green — 91 tests):**
- `main.py`, `rollup.py`, `state.py`, `s3.py`, updated tests.
- Data-driven period semantics (above).

## Commit 2 — Neon migration + archive/geometries producers

`ingestion/scripts/migrate_neon.py` performs the historical import:

- **DRY-RUN by default** (`--apply` to upload archives).
- Connects via `DATABASE_URL` (`neondb_owner`).
- Streams `real_time_observations` batched per `service_date`:
  - Carries `trip_id, stop_sequence, service_date, delay_seconds, predicted_time,
    poll_timestamp, vehicle_id` verbatim.
  - JOIN → `route_id` (trips/routes), `stop_id` (stop_times), `category`
    (`classify(delay_seconds)`).
  - Writes each date via the archive writer → `archive/observations/<sd>.parquet`, uploads.
- Seeds `archive/routes.parquet` + `archive/stops.parquet` from **current static**:
  - Present: `valid_from` = feed calendar start, `valid_to` = NULL.
  - Dropped (in `routes.txt`, absent from `trips.txt`, bus/trolley scope): `valid_from` =
    MIN(observation service_date), `valid_to` = MAX(observation service_date) —
    observation-derived, since SEPTA keeps no feed archive and the DB is the only record.
- Idempotent: skip existing `observations/<sd>.parquet` unless `--overwrite`.
- Verified (prod read-only): 42 dates (07-21 → 08-31), ~26M observations, JOINs resolve with
  **zero orphans**.

**Also lands here — `archives.py` + `geometries.json` producer** (the poller doesn't need
them to run forever; they're part of the archive/migration concern, so they ship with it,
and are then wired into the poller's refresh/prune path in the same commit):

- `archives.py` (pyarrow): `write_observations`, `write_routes_registry`,
  `write_stops_registry`, calendar-derived valid-`from`/`to` helpers.
- `geometries.json` producer: port `_load_route_geometry_inputs` from Postgres to the local
  static dict; keep the pure-Python spider-order logic; emit + upload `public/geometries.json`.
- Poller hooks: on static refresh → update/upload registries; on prune → append/upload
  `archive/observations/<sd>.parquet` BEFORE fold+delete (write failure aborts so rows
  survive for retry).

## Commit 3 — Restore / bootstrap (cutover + DR)

`ingestion/scripts/restore_state.py`:

- Pull `archive/observations/*.parquet` → bulk INSERT into a fresh `observations.db`.
- Normalize each date's `service_date` to the calendar-based semantics.
- Run the existing tail (`build_current`/`prune_window`/`refresh_daily_chronicle`) to produce
  the 7-date store window + `state/daily/` + `state/all-baseline.json` + `state/current.json`.
- Join registries by valid window to emit display metadata.

**Cutover flow on Pi:** run migrate (raws for all Neon dates) → run restore (rebuilds full
local state) → replace `observations.db` + baseline once → keep polling (UPSERTs continue
seamlessly; the one overlap day resolves in favor of raws). **DR flow:** same — re-download
`archive/`, rebuild.

## Commit 4 — Frontend cutover

- Rewrite `useDashboardData.js` to fetch `public/current.json` + `public/geometries.json`
  from a configurable base URL (`VITE_DATA_BASE_URL`, defaulting to the CloudFront domain).
- Map periods `hour/day/week/all`; adopt embedded `metadata` + `data_range`.
- Dev: serve JSON/geometries statically (drop the `/sql` Neon shim +
  `VITE_NEON_FETCH_ENDPOINT`).
- Update `deploy.yml`: remove Neon migrate job + `VITE_NEON_URL`; build against
  `VITE_DATA_BASE_URL`.
- **Codeable now; going live gated on AWS account verification** (support case
  #178794627600077) — CloudFront + `aws_s3_bucket_policy.cloudfront_public_only` blocked.
  Once unblocked: `tofu apply -var environment=dev` (2 resources), then smoke test
  (200 + CORS/TTL on `public/*`, 403 on `state/*` + `archive/*`).

## Commit 5 — Neon removal + docs

- Delete: `ingestion/poller/models.py`, `ingestion/migrations/`,
  `ingestion/scripts/setup_readonly_role.sql`, `ingestion/poller/db.py`, Postgres-bound
  `route_geometries.py` (superseded).
- Strip deps: psycopg2-binary, SQLAlchemy, alembic.
- Remove env vars: `DATABASE_URL`, `DATABASE_URL_UNPOOLED`, `NEON_BRANCH`,
  `FRONTEND_READER_PASSWORD`, `VITE_NEON_URL`, `VITE_NEON_FETCH_ENDPOINT`; remove
  `@neondatabase/serverless`.
- Rewrite AGENTS.md + SETUP.md.

### Final review — security & leaked keys

Run this review as the last step before merge/deploy, and re-sweep the repo for any
remaining secrets.

**Already verified (as of the working tree):**
- `.env` is gitignored (`git check-ignore` returns it) and has never been committed
  (`git log --all -- .env` is empty) — despite it holding live values: the Neon pooler URL
  (`npg_...`, `neondb_owner`), `FRONTEND_READER_PASSWORD`, and the AWS `AKIA...` poller
  access key + secret. None are in the repo history.
- Only `.env.example` is tracked (placeholders, safe).

**Sweep to run:**
- `git grep -E "AKIA|npg_|neondb_owner|channel_binding|S3_SECRET|DATABASE_URL=" --`
  across all tracked files. Note: `neondb_owner` is a *role name* in AGENTS.md, not a
  credential — false positive; the real connection strings and S3 keys must never appear.
- Confirm `.env` (and the new `S3_*` keys) stay out of any commit; add `.env` to
  `.gitignore` if not already byte-for-byte present.
- After Neon removal, rotate/revoke anything that referenced `DATABASE_URL*` (the Neon
  password in `npg_...`, `FRONTEND_READER_PASSWORD`).

**AWS access key handling (dev `septa-poller-dev`, `AKIAVKY3TNS3EDOYLF7W`):**
- Stored only via `tofu output -raw septa_poller_access_key_id / septa_poller_secret_access_key`
  written to `.env` **without echoing** (bash env does not persist between tool calls).
- `s3.py` reads `S3_ACCESS_KEY_ID`/`S3_SECRET_ACCESS_KEY` explicitly and never falls back to
  the default credential chain — no ambient-credential leakage.
- If the key is ever suspected leaked (or rotated), delete it: `aws iam delete-access-key`.

**Access scoping:**
- S3: poller IAM is bucket-scoped (`septa-poller-dev`), `s3:PutObject/GetObject/ListBucket`.
- Frontend reads via a read-only role / CloudFront with the `cloudfront_public_only` policy;
  only `public/` is world-readable — `state/` and `archive/` must 403.
- Neon `frontend_reader` role is SELECT-only on `latest_snapshot` (removed in this commit).

**Other possible issues to confirm in the final review:**
- **Bucket policy correctness:** after AWS verification, re-run `tofu apply -var environment=dev`
  and confirm only `public/` is exposed (200 on `public/*`, 403 on `state/*`/`archive/*`).
- **`Cache-Control` non-secret** — safe; confirmed no credentials in upload metadata.
- **No secrets logged:** uploads warn by key name only, never path content or headers.
- **`.gitignore` hygiene:** ensure `ingestion/state/` (SQLite + dailies + baseline) and any
  local `archive/` scratch are not accidentally committed (should be gitignored or git-excluded).
- added by human: 
  - audit sqlite schema & nulls & types
  - duplicated code
  - file logic separation (all s3 actions in s3.py etc)
  - pi memory
  - single budget infra alert across envs


---

## Commit 6 — Cleanup (runtime dir + S3 retry + perf)

### 1. Unify runtime dir under one `--state-dir`

The GTFS static (`data/` zip + freshness) is mutable, not static — it's state. Consolidating
the current two-folder split (`data/` `__file__`-anchored vs `state/` configurable) into **one
runtime dir** removes split-brain path resolution.

New layout (single runtime dir; default = the checkout's `state/`, so current behavior is
preserved):

```
<runtime_dir>/            # --state-dir (default: checkout state/)
  observations.db
  state.json
  all-baseline.json
  daily/<sd>.json
  latest.zip              # GTFS static (mutable, previously data/)
  freshness.txt
  current.json            # local rollup
  geometries.json         # local
```

**Code changes (Commit 6):**
- `main.py`: drop the `DATA_DIR`/`STATE_DIR` split; one `STATE_DIR` from `--state-dir`
  (default = `__file__`-anchored `ROOT/state`, overrideable). Pass the single resolved dir to
  `gtfs_static.check_and_update` and the state/rollup functions.
- `gtfs_static.py`: `check_and_update(data_dir)`/`load_local` already take the dir as a param —
  no internal change, just invoked with the unified dir.
- `state.py`, `rollup.py`: already take `state_dir` as a param — unchanged.
- Cron (Pi): single `--state-dir <abs path>`.
- Migration/restore scripts (Commits 2–3): use the same dir convention.

**Flags (per earlier discussion):** default `--state-dir` should stay `__file__`-anchored
(`ROOT/state`) and be **overrideable**, NOT default to `cwd/state` — cron's cwd is
unreliable, and a cwd-based default would silently write state to the wrong place if cron
forgets the flag. Flag name: `--state-dir` keeps continuity even though it now also holds the
GTFS zip; consider `--data-dir`/`--runtime-dir` if a neutral name is preferred (decide here).

**One-time migration on dev + Pi:** move existing `data/latest.zip` + `data/freshness.txt`
into `state/` (dev has ~22MB latest.zip).

### 2. Review S3 upload retries

(Not investigated now — queued.) Re-examine the S3 upload path in `main.py`/`s3.py`:
today it is best-effort with a single retry on exception. Confirm the retry/backoff behavior,
whether failure is distinguished for the archive-vs-public paths, and whether non-public
archive failures should abort the cycle (see the archive cadence notes). Add tests if the
retry logic is, or becomes, non-trivial.

### 3. Shrink cron timeout (data-driven)

Measured: warm poll ~5s; cold static pull ~7s (this Mac); pyarrow wheel install ~3.4s.
Old 420s was defensive against the retired Neon static-upload stall — no longer warranted.
Drop cron `timeout 420` → `timeout 90` (comfortably above worst case = static pull + first-run
dep install, without letting a hang burn 7 min). Keep `uv run` with absolute uv path.

**NOTE — superseded by §4 measurements:** a warm poll is now measured at ~60s on this Mac
(~42s of it in the `build_current` GROUP BY scans), not ~5s. Do NOT drop to `timeout 90` until
the §4 rollup work lands; until then keep the 420s headroom (a hang is still caught, and a
slow poll + `flock -n` just skips a cycle).

### 4. Poller performance (measured — time + memory)

Measured live against `deviated-septa-dev` (this Mac, 4.7M-row store, late-Aug/Sep 2026):

| Scenario | Peak RSS | Wall time |
|---|---|---|
| Regular poll (no archives) | ~188 MB | ~60 s |
| Catch-up poll (3 elapsed days archived at once) | ~1.01 GB | ~74 s |
| Static import (weekly refresh) | ~82 MB | ~5 s |
| Streaming geometry build (weekly refresh) | ~217 MB | ~2 s |

Regular poll memory (~188 MB) is fine for the 1 GB Pi. Two problems:

**A. Time — `build_current` dominates (~42s of the 60s).** The week + recent rollups are the
same 7-date window scanned twice (`rollup_routes_for_dates`/`rollup_stops_for_dates`), and the
hour/day/week scans show full-table + temp-b-tree behavior. Fixes:
1. **Dedupe week/recent** in `build_current` — compute the 7-date store rollup once, reuse for
   both `periods.week` and the `all` recent half. Halves rollup cost, ~zero risk.
2. **Covering indexes** on `observations`: `(service_date, route_id, category)` +
   `(poll_timestamp, route_id, category)` so each GROUP BY is a narrow ordered range scan.
   Trade-off: disk (table ~952 MB) + slower UPSERTs — measure on the Pi before committing.
3. If still slow, reconsider aggregating into a small rolling snapshot instead of re-scanning
   the window every minute.

**B. Memory — archive catch-up OOMs the Pi.** `_archive_elapsed_dates` materializes each
elapsed day in Python: `export_day().fetchall()` (~455K rows ≈ 252 MB) + `write_observations`'
`list(zip(*rows))` + pyarrow table (~374 MB/date). Python's allocator retains the row lists
across dates, so N lagged dates ≈ N × ~250 MB retained → 3 dates hit ~1 GB. Fixes:
1. **Stream `export_day`** — iterate a sqlite cursor and feed columns to pyarrow
   (`pa.array`/`from_arrays` per chunk, or `Table.from_batches`) instead of `fetchall()` +
   `zip(*rows)`. Cap the live row-list to one batch (~100–200K rows) at a time. Target ≤ 100 MB.
2. `s3.upload_file` already streams via boto3's managed transfer (not a whole-file read) — fine.
3. Optionally bound archives per run (archive at most one date/cycle) so a long S3 outage
   drains over several polls instead of one big spike.

Re-measure on the Pi (this Mac's Dropbox sync pessimizes IO, but the duplicate-scan, index, and
archive-materialization issues are real regardless). Gate the §3 `timeout 90` change on A
landing. Also confirm archive/prune ordering: `_archive_elapsed_dates` runs BEFORE
`prune_window`, so a date 7+ days old can be archived to S3 and folded into the baseline in the
same cycle. That's safe for the live `all` rollup (parquet is the eternal ledger, never part of
`all`), but restore must NOT fold parquet over a pre-existing baseline — keep the cutover's
"delete old `all-baseline.json`" step (see Key risks).

---

## Explicitly NOT doing

- **No full static snapshots / per-feed versioning** (SEPTA drops trips but keeps names in
  `routes.txt`; the append-only registries handle naming).
- **No `trips.parquet`** (raw observations carry `route_id` baked in).
- **No name-change tracking** (renames are invisible; a row keeps its original name).
- **No intermediate-prediction history** (by design — only final state per stop/trip/date).
- **No geometry preservation for dropped routes** (only active routes are mapped today).
- **No re-derivation of delay** (baked in; arrival_time changes in static are irrelevant).
- **No GTFS-static snapshots to S3** (superseded by the registries; revisit only if
  schedule/geometry archaeology is ever needed).

---

## Key risks & notes

- **Archive trigger + cadence are open decisions** (see the SARAA notes in the archive
  section) — resolve before implementing the archive write path.
- **Migration vs live valid-window semantics differ** (observation-derived vs
  feed-calendar-derived) — accepted; there is no better source for the past.
- **Old `state/all-baseline.json` overlap:** delete once on dev and Pi at cutover (its
  cutover-folded totals overlap the store → double count). Do NOT delete `observations.db` —
  it holds pre-cutover history the baseline needs to fold.
- **CloudFront blocked** by AWS account verification (case #178794627600077); everything is
  codeable before that clears.
- **Pi deploy notes:** rsync `ingestion/`, add dev `S3_*` keys to Pi `.env`,
  `uv sync --extra dev`, flip cron (pass `--state-dir`, see Commit 6); keep the Neon poller
  until CloudFront verifies.

---

## Dependencies

### Pi (`ingestion/pyproject.toml`)
- Add: `boto3` (present), `pyarrow` (added in Commit 2).
- Remove (Commit 5): `psycopg2-binary`, plus `alembic`, `SQLAlchemy` from dev deps.
- SQLite needs no dep — `sqlite3` is stdlib.

### Frontend (`frontend/package.json`)
- Remove (Commit 5): `@neondatabase/serverless`, `pg`.

---

## Migration sequence

1. **Commit 1** — poller runs forever (data-driven, bounded disk, no S3).
2. **Commit 2** — Neon migration + `archive/` registries + observation raws + `geometries.json`.
3. **Commit 3** — restore/bootstrap for cutover + DR.
4. **Commit 4** — frontend cutover (deploy when AWS verification clears).
5. **Commit 5** — Neon removal + docs.
6. **Commit 6** — cleanup (unify runtime dir under `--state-dir`; review S3 retries).

---

## Cost Summary

| Component | Month 1 | Month 12 |
|-----------|--------:|--------:|
| S3 storage | $0.15 | $1.50 |
| S3 egress (10 users) | $0-5 | $0-5 |
| CloudFront | $0 | $0 |
| GitHub Pages | $0 | $0 |
| Pi electricity | ~$5 | ~$5 |
| **Total** | **~$6** | **~$8** |

vs Neon: ~$50/month. Budget `deviated-septa-monthly` (~$20/mo cap) already applied.
