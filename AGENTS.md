# Deviated SEPTA — Agent Guide

## What this is

On-time performance dashboard for SEPTA bus+trolley routes. Polls SEPTA's GTFS-RT API every minute,
computes delay per stop, aggregates by route, serves a Vue 3 dashboard. **No database service** —
all compute is local to the poller host; S3 stores the static JSON the frontend reads plus the
eternal parquet ledger.

## Architecture

```
SEPTA GTFS-RT ──→ poller host (systemd poll timer every 1m)
SEPTA GTFS static ──→   │
                        ├── StaticDB (SQLite: stop_times + trips, streamed — never in RAM)
                        ├── in-memory dicts (routes, stops, calendar — tiny)
                        ├── observations.db (SQLite: 7-service-date live window)
                        ├── baseline + daily chronicle (state/*.json)
                        └── S3 PUT (best-effort)
                              public/current.json, public/geometries.json   (frontend reads)
                              state/all-baseline.json, state/daily/<sd>.json
                              state/snapshot/<sd>.parquet                    (current/unarchived)
                              archive/routes.parquet, archive/stops.parquet
                              archive/observations/<sd>.parquet             (eternal ledger)
                              releases/<sha>.tar.gz, releases/<sha>.sha256  (deploys)
                              │
                              ▼
                        S3 bucket (public/ world-readable; state/ + archive/ + releases/ private)
                              │
                              ▼
                        GitHub Pages frontend (fetches public/* JSON)
```

Production is moving to a DigitalOcean droplet; until cutover, the Raspberry Pi remains live and
then becomes legacy/rollback.

## On-time window

- Early: delay < -60s
- On-time: -60s ≤ delay ≤ 300s
- Late: delay > 300s

Scope is bus/trolley only: `route_type IN (0, 3, 11)` (0 = trolley, 3 = bus, 11 = trolleybus
59/66/75). Rail (`route_type 1`) is excluded everywhere (an M1 rail-coded line drops out of the
migrated archives accordingly).

## S3 layout

```
s3://deviated-septa-{dev|prod}/
  public/current.json      # 4-period rollup (~6 MB), Cache-Control max-age=55, stale-while-revalidate=5
  public/geometries.json   # active-route polylines
  state/                   # private: all-baseline.json, daily/<sd>.json, snapshot/<sd>.parquet
  archive/                 # private ledger: routes/stops registries + observations/<sd>.parquet
  releases/                # private CI deploy tarballs + checksums
```

Serving: `public/*` is world-readable (via a bucket policy when `use_cloudfront=false`, or
through CloudFront OAC when `use_cloudfront=true`); `state/`, `archive/`, and `releases/` are
private. See `infra/aws/`.

## Data pipeline

### Poll cycle (every 1 minute via systemd timer) — `poller/main.py`

1. **Static** — `gtfs_static.check_and_update(data_dir, static.db)`: HEAD the SEPTA feed's
   `Last-Modified`; if changed (or first run), download the zip, `import_to_sqlite` (streams
   stop_times/trips into `StaticDB`, scoped to bus/trolley), and regenerate + upload
   geometries/registries. Unchanged: just open the existing SQLite store — the hot path never
   materializes stop_times. A transient network error (WiFi/DNS) falls back to the local feed
   (treated as unchanged) and only raises when there is no local feed (bootstrap).
2. **Fetch + parse** GTFS-RT protobuf — `gtfs_rt.fetch_trip_updates` retries once (fetch+parse
   as one unit, so a truncated body also recovers); if it still fails, `FeedUnavailable` is
   caught and the cycle is **skipped** cleanly (store/`current.json` untouched, next tick retries).
3. **Extract observations** — `gtfs_rt.extract_observations(feed, static)` does per-stop point
   lookups (`static.stop_time`) and bakes `stop_id` into each observation; `main` adds
   `route_id` (`static.route_for_trip`) + category.
4. **UPSERT** into `ObservationsDB` (one row per `(trip_id, stop_sequence, service_date)`, latest
   prediction wins).
5. **Rollup** — `rollup.build_current` builds `current.json` (periods hour/day/week/all, all
   data-driven: `current_service_date` = newest service date in the feed, never wall-clock).
6. **Uploads** are best-effort (warn, never crash). `s3.upload` retries once.

### Archive pass (hourly via systemd timer) — `archiver/main.py`

1. **Archive elapsed dates** — any quiet store date strictly before `current_sd` that isn't
   already on S3 is written to `archive/observations/<sd>.parquet` and uploaded, then the local
   copy is removed (S3 is the eternal ledger). Skipped if already present (exists-skip).
   Overwrite is **fail-closed**: an existing archive is replaced only when its footer read
   succeeds and the store still holds a full day (not mid-drain); an unreadable footer aborts
   the pass before any prune.
2. **Snapshot** — current/unarchived dates are written to `state/snapshot/<sd>.parquet`
   and uploaded every hour, including when the archive step fails. A date's snapshot key is
   deleted once its final archive is durable. Upload/delete failures warn only.
3. **Prune** — dates older than the 7-date window are folded into the all-time baseline
   (`all-baseline.json`) and fully drained in one pass using bounded 20k-row delete
   batches with a short yield between commits; the baseline is saved before local
   dailies are removed, then the daily chronicle is refreshed.
4. **Uploads** are best-effort (warn, never crash). `s3.upload` retries once.

### Data integrity notes

- **Known raw-ledger gap: `2026-09-08`.** That archive holds 36,449 rows instead of the full
  770,789 (the rest are unrecoverable — the source database only holds `2026-07-21..2026-09-04`,
  and the store had drained). A transient footer-read failure made the old guard read as
  "not archived", letting a partial store overwrite it. The fix is the fail-closed archive guard
  above. The rollup stays correct: the 09-08 daily + folded `all-baseline.json` retain the full
  totals, so only the raw parquet is short. `scripts/restore_state.py` therefore folds finalized
  dates from the S3 daily chronicle rather than the raw parquet, so a DR restore reproduces the
  full 770,789 and logs a warning about the gap.


### Key files (ingestion)

| File | Role |
|------|------|
| `poller/main.py` | One poll cycle (steps above). |
| `poller/gtfs_static.py` | `StaticDB` (SQLite stop_times+trips, point lookups + iteration), `check_and_update()`, `import_to_sqlite()`, `load_local_metadata()` (routes/stops/calendar only), `active_route_ids()`. |
| `poller/gtfs_rt.py` | `fetch_trip_updates()` (retrying fetch+parse, raises `FeedUnavailable`), `extract_observations(feed, static)`, `infer_service_date`/`scheduled_to_ts`, `classify()`. |
| `poller/route_geometries.py` | Spider-walk polyline generator: `build_geometries(static, metadata)` streams stop_times from StaticDB. |
| `archiver/main.py` | Hourly raw-archive + snapshot + prune pass (steps above). |
| `core/state.py` | `ObservationsDB` (SQLite observations store), `load_archive()`, `last_service_date_for_routes()`, state.json. |
| `core/rollup.py` | `build_current()`, `prune_window()`, `refresh_daily_chronicle()`, baseline helpers. |
| `core/s3.py` | Upload/read S3 (explicit `S3_*` creds, never the default chain), pyarrow filesystem. |
| `core/archive_io.py` | Parquet writers/readers; consolidation-aware `build_registries()` (active open-ended, dropped routes closed with observation-derived `valid_to` windows, existing rows never deleted/reopened). |
| `core/config.py` | Strict `S3_BUCKET`/environment/SNS config and canonical `DATA_DIR`/`STATE_DIR`/`STATIC_DB` paths (optional `SEPTA_DATA_DIR`/`SEPTA_STATE_DIR` overrides); loads repo-root `.env` for local runs (systemd env in prod). |
| `core/constants.py` | Shared route-scope, on-time-window, archive, snapshot, and prune constants. |
| `scripts/restore_state.py` | Rebuild local state from the S3 ledger (bootstrap/DR); streams parquet in bounded batches. Enumerates dates from the union of S3 archives + S3 snapshots + S3 dailies + local dailies so a date is never dropped because its archive went missing; raw rows prefer the final archive, then the snapshot; folded dates prefer the S3 **daily chronicle** (raw archive/snapshot parquet only when no daily exists, a staged local daily as the last resort, which is then re-uploaded to S3); a full restore wipes local baseline and *stages* `daily/` (removed only on success) so it can neither double-count nor destroy a date's last copy. |
| `scripts/backfill_daily.py` | Rebuild a missing `state/daily/<sd>.json` from its raw archive. Dry-run default. Fail-closed: refuses to overwrite an existing daily, an unreadable footer, a row-count/category mismatch, or a short archive next to its neighbours. |

## Frontend

Vue 3 (Composition API `<script setup>`), pure JS, Vite, Leaflet. Lives in `frontend/`.

| File | Role |
|------|------|
| `src/lib/current.js` | Pure transform of `current.json` → flat period-tagged rows (`buildSnapshot`, `deriveTotals`). |
| `src/composables/useDashboardData.js` | Fetches `${VITE_PUBLIC_URL}/current.json` + `/geometries.json` every 60s; same return shape consumed by the components. |
| `src/components/*` | RouteTable, RouteMap, KpiHeader, TopStops. |
| `vite.config.js` | `[vue()]` + base + envDir only — no data layer, no database. |

Frontend reads root `.env` via Vite's `envDir: '..'`. `VITE_PUBLIC_URL` is the S3 `public/` URL
(e.g. `https://deviated-septa-prod.s3.amazonaws.com/public`); unset → fetch fails → error banner.

## Deployment

### DigitalOcean poller host (primary after cutover)

- OpenTofu in `infra/digitalocean/` provisions the droplet, firewall, cloud-init host prep, and
  the public CI deploy key.
- Droplet: `septa-poller-{dev|prod}`, Ubuntu 24.04 x86_64, `nyc3`, `s-1vcpu-1gb`; enable weekly
  backups at apply time.
- Releases: `/opt/septa/releases/<sha>`; `/opt/septa/current` is the active symlink. A deploy
  takes effect on the next timer tick.
- State/data: `/var/lib/septa/state` and `/var/lib/septa/data`; env: `/etc/septa/septa.env`
  (`0600`).
- Timers: `septa-poller.timer` every minute; `septa-archiver.timer` hourly at `:30`. `deploy`
  does not enable timers; `activate` does after cutover verification.
- Logs: `journalctl -u septa-poller -u septa-archiver`; timing in `/var/log/septa/*.time`
  (daily rotation, 14 kept, 10M max).
- Root SSH from the operator laptop stays key-only; CI uses the restricted `deploy` user.
- Cutover: `infra/digitalocean/cutover.py` stops the Pi, snapshots/transfers state, smoke-tests
  the droplet, and activates timers.

### AWS infra (OpenTofu, `infra/aws/`)

- Buckets `deviated-septa-{dev|prod}`, poller IAM user (bucket-scoped), monthly budget, optional
  CloudFront, GitHub OIDC deploy role scoped to `releases/*`, and `releases/` lifecycle.
- `variable "use_cloudfront"` (default false): direct-S3 serving (public bucket policy + CORS,
  `public_access_block` relaxed) vs CloudFront OAC (fully private bucket + OAC-only policy).
  Dev/prod are separate local states: `terraform.tfstate` (dev, default) and
  `terraform-prod.tfstate` (`-state=terraform-prod.tfstate -var environment=prod`). Run from
  `infra/aws/`.

### DigitalOcean infra (OpenTofu, `infra/digitalocean/`)

- Droplet, firewall, cloud-init host prep, and SSH keys for the production poller/archiver.
- Separate provider and local state from AWS; run from `infra/digitalocean/`.

### CI/CD

- `.github/workflows/deploy-poller.yml`: runs tests, builds a release tarball/checksum, uploads
  to S3 via GitHub OIDC, injects the host env, and SSHes to `deploy <sha>`. It does not activate
  timers.
- `.github/workflows/deploy-frontend.yml`: publishes the production frontend to GitHub Pages
  (the production URL is the built-in S3 default; local dev overrides `VITE_PUBLIC_URL`).
  Triggers only on `frontend/**` pushes + manual `workflow_dispatch`.
- `.github/workflows/poll.yml.disabled` is disabled; host systemd timers are the poller.

## Environment variables (local root `.env`; host `/etc/septa/septa.env`)

| Variable | Used by | Purpose |
|----------|---------|---------|
| `S3_BUCKET` | Poller/archiver/scripts | S3 bucket name (`deviated-septa-dev` or `-prod`) |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | Poller/archiver/scripts | Poller IAM creds (explicit, never default chain) |
| `SNS_TOPIC_ARN` | Failure notifier | Prod required; optional in dev (missing skips notification) |
| `SEPTA_DATA_DIR` | Poller/scripts | Override GTFS data directory (default `ingestion/data`) |
| `SEPTA_STATE_DIR` | Poller/archiver/scripts | Override local state directory (default `ingestion/state`) |
| `VITE_PUBLIC_URL` | Frontend | Optional local override; production defaults to the prod S3 `public/` URL |

AWS clients are fixed to `us-east-1`; there is no region environment override.

Locally, `core.config` loads the repo-root `.env` at import; existing env vars win and a missing
file is a no-op. On the droplet, CI writes `/etc/septa/septa.env` (`0600`) via `configure-env`;
the systemd services set `SEPTA_DATA_DIR=/var/lib/septa/data` and
`SEPTA_STATE_DIR=/var/lib/septa/state`.
Local prod creds live in `.env.prod` (gitignored); local scripts load it via `--env-file` or
pre-exported vars. `.env` and `.env.prod` are gitignored.