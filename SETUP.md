# Deviated SEPTA — Setup

## Prerequisites

- Python 3.12
- [uv](https://docs.astral.sh/uv/) (`curl -LsSf https://astral.sh/uv/install.sh | sh`)
- Node.js 18+ (for frontend only)
- AWS: an S3 bucket + poller IAM creds (see `infra/aws/`; dev or prod via OpenTofu)

---

## 1. Environment variables

Copy `.env.example` to `.env` and fill in:

| Variable | Purpose |
|---|---|
| `S3_BUCKET` | S3 bucket name (`deviated-septa-dev` or `-prod`) |
| `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` | Poller IAM creds (bucket-scoped) |
| `SNS_TOPIC_ARN` | SNS alerts topic — required in prod, optional in dev |
| `VITE_PUBLIC_URL` | Optional local frontend override (defaults to the prod S3 `public/` URL) |

Ingestion entrypoints load the repo-root `.env` via `core.config`; existing environment
variables take precedence. Production gets the same variables from systemd's
`/etc/septa/septa.env`. Prod creds live in a separate `.env.prod` (gitignored); the
poller/restore scripts load it via `--env-file` or pre-exported vars.

---

## 2. Install dependencies

```bash
cd ingestion && uv sync --extra dev
cd ../frontend && npm install
```

---

## 3. Bootstrap static data + run the poller

```bash
cd ingestion && uv run python -m poller.main
```

On first run this downloads SEPTA's GTFS static feed into `data/`, builds the SQLite `StaticDB`
(`state/static.db`), fetches real-time predictions, and rolls up `state/current.json`. It then
uploads `public/*` to S3 (best-effort).

Local state layout (all under `ingestion/`):

```
data/                  # GTFS static zip + freshness (mutable, downloaded)
state/                 # runtime + rollups
  observations.db      # 7-service-date live observations window (SQLite)
  static.db            # StaticDB (stop_times + trips)
  current.json         # 4-period rollup
  all-baseline.json    # all-time folded totals
  daily/<sd>.json      # per-service-date chronicle
  archive/             # local parquet scratch (deleted after upload)
  snapshot/            # current/unarchived snapshot scratch (deleted after upload)
```

---

## 4. Restore local state from the S3 ledger

If you're bootstrapping from scratch or recovering (DR), rebuild local state from the
`archive/observations/*.parquet` ledger plus any `state/snapshot/*.parquet` snapshots in S3:

```bash
cd ingestion && uv run python -m scripts.restore_state --dry-run   # preview
cd ingestion && uv run python -m scripts.restore_state             # apply
```

`restore_state.py` (apply by default) restores the 7-date store window + baseline, regenerates
`state/daily/` + `current.json`, and uploads the results. Add `--date YYYY-MM-DD` to rebuild a
single service date. To repair a single missing daily chronicle entry, use
`scripts/backfill_daily.py`. Current/unarchived dates can also be recovered from the hourly
`state/snapshot/<sd>.parquet` snapshots when no final archive exists.

---

## 5. Production poller (DigitalOcean)

After cutover, production runs on a DigitalOcean droplet; AWS S3 remains the data/release store.

- Provision with OpenTofu in `infra/digitalocean/`. Cloud-init installs host packages, the
  restricted `deploy` user/key, deploy scripts, systemd units, and `/var/lib/septa` directories.
- CI (`.github/workflows/deploy-poller.yml`) builds a release, uploads it to S3, writes
  `/etc/septa/septa.env` (`0600`) via `configure-env`, and runs `deploy <sha>`.
- Host paths: releases in `/opt/septa/releases/<sha>`, active symlink `/opt/septa/current`,
  state/data in `/var/lib/septa/{state,data}`.
- Timers: poller every minute, archiver hourly at `:30`. `deploy` does not enable timers;
  `activate` does after cutover verification.
- Logs/timing: `journalctl -u septa-poller -u septa-archiver`; `/var/log/septa/*.time`
  (daily rotation, 14 kept, 10M max).
- Cutover: `infra/digitalocean/cutover.py` stops the Pi, snapshots/transfers state, smoke-tests
  the droplet, and activates timers. Never run `restore_state` after copying Pi state.

The Raspberry Pi is legacy/cutover rollback only. Cutover stops and disables its cron; keep the
Pi state intact for immediate rollback, not as a long-term backup.

---

## 6. Frontend dev & deploy

```bash
cd frontend
npm run dev      # local dev (hot-reload) — fetches from VITE_PUBLIC_URL
npm run build    # production build → dist/
```

Set `VITE_PUBLIC_URL` in root `.env` to a reachable data source (e.g. the dev bucket's
`https://deviated-septa-dev.s3.amazonaws.com/public`) to develop against real data.

Deploy: push to `main` touching `frontend/**` → `.github/workflows/deploy-frontend.yml` builds
and publishes the production frontend to GitHub Pages. Production intentionally uses the built-in
prod S3 `public/` URL default; `VITE_PUBLIC_URL` is only needed for local dev overrides.