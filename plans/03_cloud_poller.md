# Cloud Poller Migration Plan

## Current decisions / cutover revisions (2026-12-14)

> This section supersedes conflicting older text below (EC2/SSM/EBS/AL2023,
> root-disabled SSH, Pi-as-long-term-rollback, and the old cutover steps).

- **Production target:** DigitalOcean Droplet (`septa-poller-${environment}`,
  `s-1vcpu-1gb`, `ubuntu-24-04-x64`, `nyc3`), local SSD. No EC2/EBS/AL2023/SSM.
  **AWS S3 is retained** for public files, state, archive ledger, and releases.
- **Code:** one SHA-versioned release in `/opt/septa/releases/<sha>`, activated by
  `/opt/septa/current`; two one-shot systemd timers (poller every minute, archiver
  hourly at `:30`); local SQLite store at `/var/lib/septa/state`.
- **SSH:** keep root SSH from the operator laptop, key-only, separate from CI:
  `PermitRootLogin prohibit-password`, `PasswordAuthentication no`,
  `AllowUsers root deploy`. The GitHub deploy key remains in
  `/home/deploy/.ssh/authorized_keys` with the forced command. **Do not use the old
  root-disabled `PermitRootLogin no` / `AllowUsers deploy` hardening.** Fail2ban is
  intentionally not installed.
- **CI must exist before cutover:** GitHub Actions OIDC role + S3 `releases/`
  lifecycle + `.github/workflows/deploy-poller.yml`; SSH as `deploy`, sync env via
  `configure-env`, then run `deploy <sha>`. Details below.
- **Secret delivery (2026-12-14):** no secret manager on the droplet and no app
  secrets in `user_data`/Terraform state. Cloud-init installs host prep + public
  deploy key only; GitHub `production` holds S3 env values and CI pipes them over
  SSH to restricted `configure-env`, which atomically writes `/etc/septa/septa.env`
  (`0600`). DO Secrets Manager has no Droplet instance identity/role (access needs a
  `secret:read` API token), so it would only move the bootstrap secret.
- **Cutover activation:** `deploy` does not enable timers. CI installs env + release
  before state transfer; `activate` (or root) enables timers only after verification.
- **Backups:** enable DigitalOcean weekly backups before creating production. There
  is still **no live-state backup**; a drive failure loses the current unarchived
  service date. The Pi snapshot is only a cutover transfer artifact, not a DR
  backup — it is stale within days. `restore_state` rebuilds from S3 archives and
  dailies, but current code has a gap: `refresh_daily_chronicle()` skips
  `current_service_date`, `_archive_elapsed_dates()` archives only elapsed dates, and
  `restore_state` does not read `public/current.json`. Verify/fix this if current-day
  counts must be recoverable, and plan a live-state backup.
- **Deferred decision (2026-12-14):** live-state backup and the current-day restore
  gap are intentionally deferred; revisit both after the migration. Until then, a
  host loss can lose the current unarchived service date, and S3 should not be
  treated as current-day DR coverage.
- **Cutover:** briefly stop the Pi (accepted downtime), snapshot `observations.db`
  using Python's `sqlite3.Connection.backup()` (the Pi has no `sqlite3` CLI), transfer
  state/GTFS to the new host, verify, then run one manual poll + one archiver pass
  before enabling timers. **Never run `restore_state` after copying Pi state.**
- **Pi snapshot is not rollback after days:** keep the Pi state only for immediate
  cutover rollback; retire the Pi once the droplet is stable. Do not rely on it for
  later recovery.

### Live Pi facts (verified read-only, 2026-12-14)

- Pi is on old commit `f63fdb9`, has no `core/` or separate `archiver/`, and runs
  the old monolithic `poller.main` (which archives/prunes inline).
- Crontab has only `wifi-watchdog` and the poller; there is **no separate archiver
  cron**.
- `observations.db`: ~1.2 GB, ~4.53M rows; store dates `2026-12-08..2026-12-14`;
  baseline through `2026-12-07`; disk 83% used (~2.5 GB free).
- `sqlite3` CLI is not installed.
- The live DB schema/indexes match the split code's `ObservationsStore`; compatibility
  is expected but the new split code has not run in production yet. Rehearse first.
- Cutover snapshot: stop poller, wait for in-flight process, consider pausing
  `wifi-watchdog`, snapshot with Python, stream to new host, exclude
  `state/archive/` scratch, copy `state.json`, `all-baseline.json`, `daily/`,
  `data/latest.zip`/`freshness.txt`, and verify `PRAGMA quick_check` + row counts.

### Other pre-cutover fixes

- `bootstrap.sh` needs sibling `systemd/`, `bin/`, `sudoers/`, `ssh/`; cloud-init
  will stage the bundle (manual fallback: copy the directory; do not pipe the
  script). `--env-file` is already implemented for manual use. Add `--prepare-host`
  for cloud-init: install host prep without requiring a release/tarball/env and
  without creating an empty env file or starting timers.
- Update bootstrap help/Next text for the new remote commands
  (`deploy <sha>`, `configure-env`, `activate`), not just `deploy <sha>`.
- Provision the droplet with Terraform `user_data` + `cloud-init`; it stages the
  bootstrap bundle and public deploy key, then runs
  `bootstrap.sh --prepare-host --deploy-public-key ...`. No env/private key/secrets
  in `user_data`. `user_data` is immutable after creation; normal updates go through
  CI, not Terraform.
- Manual commands must export `/etc/septa/septa.env`,
  `SEPTA_DATA_DIR=/var/lib/septa/data`, `SEPTA_STATE_DIR=/var/lib/septa/state`, and
  use `/opt/septa/current/ingestion/.venv/bin/python`; `core/paths.py` otherwise
  defaults to release-local dirs and loads a release-root `.env`.
- S3 uploads are best-effort and exit 0; verify prod `public/current.json`
  `Last-Modified`/`updated_at`, not just systemd status. Add log rotation/caps for
  `/var/log/septa/*.time` and a stale-data alert.
- Disable swap before bootstrap (script aborts if active). Update stale references in
  `AGENTS.md`, `SETUP.md`, and `readme.md`.

### CI/release implementation (before cutover)

- In `infra/aws/`: add a GitHub OIDC provider (prod state; import if already present),
  an IAM role trusting the GitHub `production` environment
  (`repo:imaus10/deviated-septa:environment:production`, audience
  `sts.amazonaws.com`), `s3:PutObject` only on
  `arn:aws:s3:::deviated-septa-prod/releases/*`, a role ARN output, and a `releases/`
  lifecycle rule (e.g. 90 days + abort incomplete multipart uploads).
- Add `.github/workflows/deploy-poller.yml`: trigger on `push` to `main` for
  `ingestion/**` and `workflow_dispatch`; `contents: read`, `id-token: write`; GitHub
  Environment `production` approval; run tests; build `releases/<sha>.tar.gz` and
  `.sha256` from the committed `ingestion/` tree; upload with OIDC; SSH as `deploy`
  with a dedicated CI key + pinned known_hosts; pipe the S3 env over stdin to
  `configure-env`, then run `deploy <sha>`; check public `current.json` for
  freshness. `deploy` does not activate timers.
- GitHub config: `AWS_DEPLOY_ROLE_ARN` (var/secret), `S3_BUCKET=deviated-septa-prod`
  (var), `S3_REGION` (var, default `us-east-1`), `S3_ACCESS_KEY_ID` /
  `S3_SECRET_ACCESS_KEY` (secrets; existing poller IAM user), `DO_DEPLOY_HOST`,
  `DO_DEPLOY_SSH_PRIVATE_KEY`, `DO_DEPLOY_KNOWN_HOSTS`. Never put the laptop root key
  in GitHub. The OIDC role only uploads `releases/*`; the host S3 credentials are
  injected separately.
- No DO Secrets Manager/bootstrap token on the host; GitHub is the source of truth
  for env values. Rotate the poller S3 credentials after cutover because the Pi held
  the old copy.
- Test via `workflow_dispatch` before relying on push-to-main deploys.

## Migration runbook (execute in order)

This is the production sequence. The Pi stays live until the cutover step; the earlier steps only
prepare the droplet, CI, and credentials. The exploratory `doctl` path in Phase 2.0 is not the
production path.

### 0. One-time inputs and keys

- Local tools: `tofu`, `aws`, `ssh`, `python3`, and access to the prod AWS state and the
  DigitalOcean account.
- A DigitalOcean API token exported for OpenTofu as `DIGITALOCEAN_TOKEN`
  (`export DIGITALOCEAN_TOKEN=...`). `doctl auth` does not configure OpenTofu. The token needs
  read/create/update/delete for Droplets, SSH keys, Firewalls, and tags, plus read access for
  images, regions, sizes, and account. Trial or read-only tokens may lack firewall/tag scopes;
  verify with a read-only API call or the DO console and create a new scoped token if any call
  returns 403. Keep the token local; it does not go on the droplet, in `user_data`, in
  Terraform state, or in GitHub.
- Generate a dedicated operator root key and a dedicated CI deploy keypair:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/septa_do_root -C "septa-root"
ssh-keygen -t ed25519 -f ~/.ssh/septa_deploy_ci -C "septa-ci-deploy"
```

- The **public** operator key is the droplet root key.
- The **public** CI key goes to Terraform as `deploy_public_key`; it is installed for the
  restricted `deploy` user by cloud-init.
- The **private** CI key goes only to GitHub Actions.
- Never place private keys or S3 credentials in Terraform or `user_data`.

### 1. Apply AWS changes

From `infra/aws/`, review and apply the prod state:

```sh
tofu apply -state=terraform-prod.tfstate -var environment=prod
```

This adds the GitHub OIDC role/lifecycle changes. Capture the `github_deploy_role_arn` output.

If the GitHub OIDC provider already exists in AWS, import it before applying instead of trying
to create a duplicate.

### 2. Provision the droplet

From `infra/digitalocean/`, apply with `environment=prod`, the operator public key, the CI deploy
public key, and `enable_backups=true`:

```sh
tofu apply \
  -var environment=prod \
  -var ssh_public_key="$(cat ~/.ssh/septa_do_root.pub)" \
  -var deploy_public_key="$(cat ~/.ssh/septa_deploy_ci.pub)" \
  -var enable_backups=true
```

Capture `ipv4_address`. Cloud-init installs host packages, creates the restricted `deploy` user,
installs the CI public key, applies SSH hardening, and stages the deploy scripts/systemd units.
It installs the timers **without enabling them** and does not write env or S3 secrets.

```sh
IP=$(tofu output -raw ipv4_address)
ssh -i ~/.ssh/septa_do_root root@$IP 'cloud-init status --wait'
ssh -i ~/.ssh/septa_do_root root@$IP 'cloud-init status --long'
```

### 3. Configure GitHub `production`

Create the GitHub `production` environment and set:

| Name | Type | Value |
|------|------|-------|
| `AWS_DEPLOY_ROLE_ARN` | variable | output from step 1 |
| `S3_BUCKET` | variable | `deviated-septa-prod` |
| `S3_REGION` | variable | `us-east-1` (or the bucket region) |
| `S3_ACCESS_KEY_ID` | secret | existing poller IAM access key |
| `S3_SECRET_ACCESS_KEY` | secret | existing poller IAM secret |
| `DO_DEPLOY_HOST` | secret | droplet public IPv4 |
| `DO_DEPLOY_SSH_PRIVATE_KEY` | secret | private half of `septa_deploy_ci` |
| `DO_DEPLOY_KNOWN_HOSTS` | secret | pinned droplet host key |

Populate `DO_DEPLOY_KNOWN_HOSTS` from the droplet and verify the fingerprint against the
provider/console before trusting `ssh-keyscan` output.

### 4. First deploy via `workflow_dispatch`

Run `.github/workflows/deploy-poller.yml` manually on `main` before relying on push deploys.
The workflow runs tests, builds/uploads the release through OIDC, injects the host env through
`configure-env`, and runs `deploy <sha>`.

Verify on the droplet:

- `/opt/septa/current` points at the expected release.
- `/opt/septa/current/ingestion/.venv/bin/python` exists.
- `/etc/septa/septa.env` is mode `0600` and has the intended S3 values.
- The poller/archiver timers are installed but disabled and inactive.
- S3 credentials work and the host has enough free disk.

`deploy` does not enable timers. Timers remain off until cutover activation.

### 5. Rehearse

Exercise the split poller/archiver against dev or a copied-state database before touching prod
state. Verify memory headroom, poll/archive duration, concurrent behavior, and S3 uploads.
Use the Phase 2.0 validation as the checklist; if it was already completed, record the result
rather than rerunning it blindly. Do not rehearse against the live Pi state.

### 6. Dry-run cutover

From the operator laptop:

```sh
DO_HOST=root@<droplet-ip> python3 infra/digitalocean/cutover.py --dry-run
```

This checks the Pi, droplet, S3 access, disk space, and timer state. It does not stop the Pi or
write state.

### 7. Run cutover

```sh
DO_HOST=root@<droplet-ip> python3 infra/digitalocean/cutover.py
```

The script stops/disables Pi cron, waits for in-flight Pi processes, snapshots and transfers the
SQLite store/state/GTFS data, verifies row counts and dates, installs state, runs one manual poll
and archiver pass, checks local and S3 `current.json` freshness, then activates timers.

Use `--force` only if the droplet already has state that should be replaced; the old state is
moved aside. On failure the Pi remains stopped/disabled and droplet timers stay off by design.

**Do not run `restore_state.py` after copying Pi state.**

Rollback if needed: disable the droplet timers, then re-enable Pi cron. Keep the Pi state intact
for immediate rollback.

### 8. Validate production

- Both systemd timers are active.
- `journalctl -u septa-poller -u septa-archiver` shows successful cycles.
- S3 `public/current.json` is fresh and advancing.
- Pi cron is disabled; Pi state is retained for rollback.
- Rotate the poller S3 credentials after cutover, update the GitHub secret, rerun
  `configure-env`/deploy, and verify the next poll still uploads.

### 9. Stabilize and retire

Keep the Pi and its state only for immediate rollback. Once the droplet has run cleanly long
enough to trust, retire the Pi and remove its state. Revisit the deferred live-state backup and
current-day restore decisions from the Deferred section.

## Why move off the Pi

The Pi is the single point of failure for the whole pipeline: it polls SEPTA every
minute, computes the rollups, and publishes `current.json` to S3. Storage has already
moved to S3 — compute is the last piece on hardware.

### Why not a serverless store (Lambda / Fargate / managed DB)

The deciding constraint is the **live SQLite store**: ~1.06 GiB on local disk, with
`PRIMARY KEY (trip_id, stop_sequence, service_date)` doing *write-time dedup* — we
poll each vehicle many times per arrival and keep only the latest prediction. That
requirement rules out the "easy" serverless paths:

| Option | Why it fails |
|---|---|
| Lambda, Fargate, App Runner | No persistent local disk; SQLite needs one |
| Lambda + EFS | WAL shared-memory/fsync semantics conflict with NFS file locking; high latency and corruption risk |
| Append-only parquet + DuckDB | Can't dedup at write time → ~36M raw rows/day vs ~0.8M deduped (~45×), read-time window functions over ~250M rows/rollup, parquet fetched over the network each minute. `daily/*.json` are already aggregated totals, so the current week rollup is cheaper than this alternative. |
| DynamoDB / RDS / Aurora | Upsert-by-unique-key works, but ~$1,350/mo (1.08B writes), ~$30–45/mo (DB + separate compute), ~$44/mo floor respectively — 5–200× over budget |

**Write-time dedup via a unique constraint + a ≤$20/mo budget ⇒ local mutable SQLite
is genuinely the right store ⇒ a small always-on DigitalOcean Droplet is the target
compute.** This preserves the design without EC2/EBS/SSM.

### Cost

| Item | /mo |
|------|-----|
| DigitalOcean s-1vcpu-1gb droplet (nyc3) | ~$6 |
| DigitalOcean weekly backups (~20%) | ~$1.20 |
| S3 for release tarballs (negligible) | ~$0.01 |
| Data transfer (SEPTA ingress, S3 egress) | $0 |
| **Total** | **≈ $7.20/mo** |

No EC2 Savings Plan, EBS, or CloudWatch. If 1 GB RAM proves tight after validation,
resize the droplet to 2 GB.

For scale: the measured poll cycle is **55.9s / 65.9s / 72.8s** (avg ≈ 65s), ~25k
observations/cycle. At ~43k invocations/month × ~65–70s × 1–2 GB, Lambda compute
alone would be ~$35–90/mo (x86; ~20% less on arm64) — and it still couldn't host the
store.

## Decisions locked

- Always-on **DigitalOcean Droplet** (`s-1vcpu-1gb`, `ubuntu-24-04-x64`, `nyc3`),
  local SSD, weekly backups enabled. Keep **AWS S3** for data/releases. No
  EC2/EBS/AL2023/SSM.
- **One SHA-versioned release** on the host, two one-shot `python -m` processes
  (poller + archiver), each triggered by its own host **systemd timer**. No Docker.
- **uv** installs pinned deps from `uv.lock` into a per-release venv; releases are
  activated by a symlink flip.
- **CI over SSH** as a restricted `deploy` user with a forced command. Root SSH from
  the operator laptop remains available key-only, separate from the deploy key.
- **Static `S3_*` keys** in `/etc/septa/septa.env` (explicit credentials, never the
  default chain). No IAM instance profile.
- **Do not install fail2ban.**
- Keep the **1-minute poll cadence**.
- Pull archive/prune into a **separate hourly archiver**.
- Land the **streaming archive fix first**.
- Excluded: Lambda/EFS/Fargate/ECS/CodeDeploy; the uncommitted
  integrity/quarantine work (`integrity.py`, `PLAN_DATA_AUDIT.md`) — design against
  committed code. The 2026-09-08 fail-closed archive guard **is committed**
  (`3925759`) and must be preserved.

## Architecture

```
GitHub Actions (OIDC) ──build release tarball (uv.lock + code)──> S3 releases/
        └──SSH forced-command──> configure-env (env via stdin) → deploy <sha>
                                 └──> install /opt/septa/releases/<sha>/
                                      uv sync --frozen → flip current

Terraform user_data/cloud-init ──public bootstrap files + deploy public key──>
        host prep (no secrets) ──> bootstrap.sh --prepare-host

Host (DigitalOcean Droplet, Ubuntu 24.04 x86_64, nyc3):
  /var/lib/septa/data/       ← GTFS latest.zip + freshness.txt (+ static.db)
  /var/lib/septa/state/      ← SQLite + state files on local SSD
  /opt/septa/current         ← symlink to active SHA release (venv inside)
  systemd timer *:0/1 ──> /opt/septa/current/ingestion/.venv/bin/python -m poller
  systemd timer @ :30 ──> /opt/septa/current/ingestion/.venv/bin/python -m archiver
  bootstrap.sh --prepare-host ← cloud-init host prep (deps, units, deploy user, hardening)
  septa-{deploy,configure-env,activate} ← restricted root commands
```

S3 (unchanged): public/*, state/*, archive/* — eternal ledger; frontend reads public/*
Plus `releases/<sha>.tar.gz` + `releases/<sha>.sha256` for deploys.

### Why one-shot processes and host timers

The archiver needs its own memory budget and must not delay the 1-minute poll. Two
separate one-shot systemd services give that with native `MemoryMax=512M` caps — no
container daemon needed. The host owns scheduling + local state + the active
release; processes own only app code. A long-running service with an internal loop
was rejected: a memory spike could kill scheduling and the failure/log story is
worse.

### Deploy mechanics

1. CI builds a versioned release (code + `uv.lock`, pinned by commit SHA) and uploads
   it to S3 `releases/<sha>.tar.gz` + `<sha>.sha256` using GitHub OIDC.
2. CI SSHes as `deploy@<droplet>` with a dedicated key. The forced-command wrapper
   allows only `deploy <40-hex-sha>`, `configure-env`, and `activate`. CI pipes the
   S3 env over stdin to `configure-env` (validated allowlist, atomic `0600` write),
   then runs `deploy <sha>`. `septa-deploy` downloads the release, verifies the
   checksum, extracts to `/opt/septa/releases/<sha>/`, runs `uv sync --frozen`,
   smoke-tests imports, and flips `/opt/septa/current`.
3. Services exec `/opt/septa/current/ingestion/.venv/bin/python -m …`. A symlink flip
   takes effect on the **next tick** with no restart or `daemon-reload`.
4. Rollback = redeploy the previous SHA (release dirs are retained; newest 5 kept).
   Root SSH from the operator laptop is separate and remains available.
5. `deploy` leaves timers untouched. `activate` enables the poller/archiver timers
   after cutover state is verified; normal releases take effect on the next tick.

**Startup cost:** a fresh Python process importing pyarrow/boto3/protobuf is ~1–2s
against a ~60s cycle. No container runtime or image pull — less overhead than the
original Docker variant.

**Timer/unit-file changes:** deferred until actually needed. When that happens,
either update the files over root SSH and run `systemctl daemon-reload &&
systemctl restart <timer>`, or replace the droplet and restore state. No machinery
for this in v1.

## Phase 0 — stream the archive export (land first)

The archive step, not the poll, is the memory risk (`PLAN.md:437-478`):

| Scenario | Peak RSS | Wall time |
|---|---|---|
| Regular poll (no archive) | ~188 MB | ~60 s |
| Catch-up poll (3 elapsed days at once) | **~1.01 GB** | ~74 s |

Cause: `export_day().fetchall()` materializes ~455K rows ≈ 252 MB/date, then
`write_observations` does `list(zip(*rows))` + a full Arrow table ≈ 374 MB/date, with
Python retaining the row lists across dates. On a 1 GB droplet that OOMs — and
since archive runs before `current.json` is published (`main.py:303` vs `:328`), an
OOM also means a stale frontend.

Fix (`PLAN.md:461-470`): iterate a SQLite cursor into Arrow batches of 100–200K rows
(`pa.array`/`from_arrays` per chunk or `Table.from_batches`) instead of `fetchall()` +
`zip(*rows)`. Cap the live row list to one batch. Archive at most one date per run.
Target ≤ 100 MB peak. `s3.upload_file` already streams via boto3's managed transfer —
leave it alone. Land with tests before any infrastructure work.

## Phase 1 — split the slow path

New `archiver/main.py`:

- Find elapsed dates from SQLite alone: `sd < newest_sd` and the date's `max_poll`
  older than the 60-minute quiet window. No handoff file needed — the poller saves
  `state.json` each cycle.
- Stream archive → S3 → **prune** → fold baseline → refresh daily chronicle → upload.
- Drain each aged-out date fully in that same run using `PRUNE_DELETE_CHUNK` committed
  batches and a `PRUNE_BATCH_PAUSE_SECONDS` yield between them. Save the folded
  baseline before removing local dailies; cross-run draining is only crash recovery.

**Fast path — poller:** static check → fetch → extract → upsert → compute `current_sd`
→ rollup → publish `current.json` → save state.

### Why the split is safe

- **The poller has already committed its data before archive starts:**
  `db.upsert(rows)` at `main.py:288` precedes `_archive_elapsed_dates()` at
  `main.py:303`. Archive only touches elapsed dates, never the current poll's rows.
  There is no logical dependency on the current tick.
- **~6 days of slack:** archive becomes eligible ~1 day after a date drops from the
  feed, while prune only touches dates older than the 7-service-date window. So
  archive/prune are not minute-critical work.
- **Archive-before-prune invariant preserved:** both live in the archiver process,
  so the 2026-09-08 short-archive failure mode cannot recur.
- **Disjoint date ranges:** poller writes current dates, archiver reads/deletes old
  dates. SQLite WAL (`state.py:80`) allows concurrent readers and writers.
- **Single writer for `archive/observations/<sd>.parquet`:** only the archiver.
- **Atomic file handoffs:** `state.json`, `all-baseline.json`, `daily/*.json` — poller
  reads, archiver writes (atomic tmp + replace, `state.py:63-70`).

**Accepted behavior change:** `all-baseline.json` and the daily chronicle update
hourly instead of minutely. They change slowly (straggler corrections), so this is
expected to be fine. The `week` rollup (`rollup.py:339-350`) reads daily JSON where
present and falls back to a SQLite scan, and `all` (`rollup.py:352-369`) merges the
baseline with live store dates — both keep working unchanged, with up to an hour of
lag on straggler corrections.

**Known SQLite cost (not a blocker):** `service_date_stats()` is covered by
`idx_observations_sd_poll` (`state.py:48-49`) — a sequential scan over ~4.7M index
entries (~1–3s), once an hour. `export_day()` is a single-date range scan, read-only.
Neither blocks the poller's UPSERTs; offset timers (:00 vs :30) avoid disk I/O overlap.

**Rollup context:** `build_current` (`rollup.py:312-372`) runs every poll and builds
four periods from SQLite: `hour` (last 3600s of `poll_timestamp`), `day` (current
service date), `week` (7 service dates), `all` (baseline + live store). It takes
~3–6s on the Pi; the dominant poll cost is the upsert (27–45s). No rollup
optimization is in scope for this migration.

## Phase 2 — deploy

### 0. Pre-deploy 1 GB validation (DigitalOcean)

> **Note:** this validation is exploratory. Steps 1–5 below may need revision once
> results are in; they are intentionally left as-is rather than squared with this test.

Purpose: cheaply validate that the live store, poller, and archiver fit in **1 GB**
on the target DigitalOcean droplet. This is memory/concurrency validation only; the
production droplet is also x86_64 with local SSD. The old EC2/EBS validation is out
of scope.

Current data situation: dev holds only 16 archives through `2026-09-01` (no baseline,
stale `current.json`); prod holds 141 archives through `2026-12-08` plus baseline. Use
the latest prod window mirrored into dev for a representative store.

#### 0.1 Mirror data into dev

- Read from prod, write to dev. Never upload to prod.
- Copy the latest ~10 prod archives (`2026-11-29..2026-12-08`) and matching
  `state/daily/*.json` into `deviated-septa-dev`.
- Optionally copy `state/all-baseline.json` and `public/current.json` for comparison;
  restore rebuilds them.
- Leave existing dev objects in place. Restore folds older dev dates into the
  baseline; harmless, just slower.

#### 0.2 Provision with `doctl`

```sh
brew install doctl
doctl auth init
doctl compute ssh-key list
doctl compute droplet create septa-memtest \
  --size s-1vcpu-1gb \
  --image ubuntu-24-04-x64 \
  --region nyc3 \
  --ssh-keys <fingerprint> \
  --wait
```

Firewall: inbound SSH from the operator IP only; outbound 443. Verify no swap is
active and disable/remove any DigitalOcean-provided swap to match `MemorySwapMax=0`.

#### 0.3 Host setup

- Install `git`, `curl`, `ca-certificates`, `sqlite3`, `time`; install `uv` and a
  pinned Python 3.12.
- Layout:
  - `/opt/septa/releases/<sha>/` — code + `.venv`
  - `/var/lib/septa/data/` — GTFS `latest.zip` + `freshness.txt`
  - `/var/lib/septa/state/` — SQLite + state files
  - `/etc/septa/septa.env` — mode `0600`, **dev** S3 credentials
- Package from a pinned SHA. Do not copy root `.env`/`.env.prod`.
- Copy the current GTFS `latest.zip` from the Pi; do not copy `static.db` (let the
  first poll rebuild it and measure that path).
- Run `uv sync --frozen` from `ingestion/`.

#### 0.4 Restore and verify

Export:

```sh
SEPTA_DATA_DIR=/var/lib/septa/data
SEPTA_STATE_DIR=/var/lib/septa/state
S3_BUCKET=deviated-septa-dev
# dev S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY
```

Run `python -m scripts.restore_state --dry-run`, then apply under `/usr/bin/time -v`.
Verify:

- 7 store dates ending at the mirrored prod date;
- `observations.db` near the expected ~1 GB;
- per-date row counts match the copied dailies;
- `current.json`, dailies, and baseline regenerated in dev.

#### 0.5 Run under systemd

- `septa-poller.service`: `Type=oneshot`,
  `WorkingDirectory=/opt/septa/current/ingestion`, `MemoryMax=512M`,
  `MemorySwapMax=0`, `TimeoutStartSec=420`.
- `septa-poller.timer`: `OnCalendar=*:0/1`, `AccuracySec=1s`.
- `septa-archiver.service`: same caps plus `TimeoutStartSec=30min`; hourly at `:30`.
- Wrap both with `/usr/bin/time -v -o /var/log/septa/<job>.time`.
- Start poller and confirm ≥3 successful cycles and fresh `current.json`.

#### 0.6 Exercise archive, prune, and overlap

- Delete one copied archive key **in dev only**, then run the archiver manually;
  confirm it re-streams and re-uploads that date.
- Let the archiver run against the 10-date mirror so at least 3 aged-out dates exercise
  prune/fold; measure the one-run full-drain duration and WAL growth.
- Start an archiver run while a poll is in flight; record both RSS and host free memory.
- Observe for 6–24 hours: `journalctl`, OOM kills, `systemctl show -p MemoryPeak`,
  poll/archive durations, upload failures.

#### 0.7 Pass/fail and teardown

Pass if:

- no OOM or restart;
- poller peak <512 MB, archiver peak <512 MB;
- concurrent host headroom >~150 MB;
- poll <60 s, archiver <1 h;
- no upload failures; current date/state consistent.

If marginal: lower `OBSERVATION_BATCH_SIZE` or adjust archiver timing first. If still
failing, choose a 2 GB DigitalOcean droplet.

On a pass, tune `PRUNE_DELETE_CHUNK` for the target host before production. The 20k
value is conservative for the Pi's SD card; use the measured full-drain time and WAL
growth on the 1 GB host to pick the production batch size (keep the 50 ms yield via
`PRUNE_BATCH_PAUSE_SECONDS`).

Teardown: `doctl compute droplet delete septa-memtest --force`, remove local mirror
temp files. Leave dev data in place unless explicitly cleaned up.

No application code changes are needed for this validation. Use the same Ubuntu
24.04 bootstrap path as production; there is no AL2023 target.

### 1. Credential handling

- The host still uses explicit `S3_*` credentials in `/etc/septa/septa.env`
  (mode `0600`), loaded by systemd and manual commands. Never use the default AWS
  credential chain or commit `.env*` files.
- Secrets live in the GitHub `production` environment, not Terraform or cloud-init.
  CI pipes them over SSH to `configure-env`, which allowlists expected keys and
  writes the env atomically. `user_data` contains only public bootstrap files and
  the public deploy key.
- No DigitalOcean Secrets Manager on the droplet. As of 2026-12-14, Droplets have
  no instance identity/role for it; access requires a DO API token with
  `secret:read`, which would just be another bootstrap secret. AWS IAM Roles
  Anywhere is out of scope for v1.
- CI uses a separate GitHub OIDC role scoped to `releases/*`; the droplet does not
  use OIDC. The OIDC role cannot read S3; host S3 credentials are injected from
  GitHub Secrets separately.
- Rotate the poller S3 credentials after cutover because the Pi held the old copy.

### 2. DigitalOcean OpenTofu (`infra/digitalocean/`)

Keep the existing `infra/aws/` root for AWS S3/CloudFront/IAM. Add a separate DigitalOcean root
with its own local state.

- `digitalocean` provider; token from the environment, never committed.
- `digitalocean_ssh_key` for the operator/bootstrap **root** key (laptop).
- `digitalocean_droplet`: `septa-poller-${var.environment}`, `s-1vcpu-1gb`,
  `ubuntu-24-04-x64`, `nyc3`, monitoring enabled, **weekly backups enabled**,
  tags.
- `user_data` rendered from `cloud-init.yaml.tftpl`: stage the bootstrap bundle +
  **public** deploy key, run `bootstrap.sh --prepare-host`. No env, private key, or
  app secrets. Add a `deploy_public_key` variable. `user_data` is immutable after
  creation; normal updates go through CI, not Terraform.
- `digitalocean_firewall`: inbound TCP 22 (key-only SSH; no passwords), outbound
  TCP 80/443 + UDP 53/123. No other inbound. Keep port 22 reachable by CI runners
  (firewall is world-open by default) or CI deploys will fail.
- Outputs: droplet ID, public IPv4, root/deploy SSH commands.
- No EC2/EBS/IAM instance profile/SSM. No volume initially; `/var/lib/septa` is
  local SSD, and there is **no live-state backup** yet (see DR gap below).
- Add `infra/digitalocean/*.tfstate` to `.gitignore`; apply with `tofu -chdir=infra/digitalocean`.

### 3. Bootstrap

`infra/digitalocean/bootstrap.sh` is the production path (Ubuntu 24.04 x86_64). Extend it to:

- install AWS CLI v2 via the official zip installer (Ubuntu 24.04 has no
  `awscli` apt candidate), Python + `uv` (pinned 3.12);
- create the non-root `deploy` user and install
  `/usr/local/sbin/septa-deploy`, `septa-deploy-wrapper`,
  `septa-configure-env`, and `septa-activate`;
- harden SSH while **keeping root key-only access from the laptop**:
  `PasswordAuthentication no`, `KbdInteractiveAuthentication no`,
  `PermitRootLogin prohibit-password`, `PubkeyAuthentication yes`,
  `AllowUsers root deploy`;
- accept `--deploy-public-key PATH` and restrict the CI key in `deploy`'s
  `authorized_keys` with
  `command="/usr/local/sbin/septa-deploy-wrapper",no-pty,no-port-forwarding,no-agent-forwarding,no-user-rc`;
  this key is separate from the root key; no fail2ban;
- allow the deploy user to run only the wrapper/deploy/configure-env/activate scripts
  via `sudoers` `NOPASSWD`;
- create `/opt/septa/releases/`, `/var/lib/septa/{data,state}`, and `/etc/septa`;
  install the static units from `infra/digitalocean/systemd/`. In `--prepare-host`
  mode do not create `/etc/septa/septa.env` (CI creates it);
- add `--prepare-host` (cloud-init path): skip release/tarball/env checks, do not
  create an empty env file, and do not enable timers. Keep `--env-file` for manual
  bootstrap/fallback;
- write the wrapper so it accepts only `deploy <40-hex-sha>`, `configure-env`, and
  `activate`, and never passes `SSH_ORIGINAL_COMMAND` to a shell. `configure-env`
  reads stdin, allowlists `S3_*` keys, and atomically writes `septa.env` (`0600`);
  `activate` enables timers only after env + release exist.

Cloud-init stages the entire `infra/digitalocean/` bundle (with `systemd/`, `bin/`,
`sudoers/`, `ssh/`) and public deploy key, then runs `bootstrap.sh --prepare-host`;
piping only `bootstrap.sh` fails. For manual fallback, copy the bundle directory and
run the same prepare-host command over root SSH. Do not pass the prod env via
cloud-init/user_data. After the hardening reload, open a second root SSH session from
the laptop to prove access still works before closing the first. Leave timers disabled
until CI has configured env + deployed the release and cutover state is verified.
No EBS mount, no AL2023.

Cutover snapshot note: the Pi has **no `sqlite3` CLI**, so use its venv Python with
`sqlite3.Connection.backup()` after stopping the poller. Exclude
`state/archive/` scratch, stream the snapshot to the new host, and verify
`PRAGMA quick_check` + row counts. Do not run `restore_state` after copying Pi state.

Both services: `Type=oneshot`, `MemoryMax=512M`, `MemorySwapMax=0`,
`ExecStart=/opt/septa/current/ingestion/.venv/bin/python -m poller` (or `archiver`).
Archiver also gets `TimeoutStartSec=30min`, `Nice=10`, `IOSchedulingClass=idle`.
Logs go to journald.

### 4. CI workflow

`.github/workflows/deploy-poller.yml`: trigger on `ingestion/**` or the workflow,
with `contents: read` + `id-token: write`.

Build:

- checkout the exact SHA; `uv sync --frozen --extra dev`; `uv run pytest`;
- build `release-<sha>.tar.gz` containing `ingestion/` + `uv.lock`; write
  `release-<sha>.sha256`;
- upload both to the private S3 `releases/` prefix as `<sha>.tar.gz` +
  `<sha>.sha256` with lifecycle expiry.

Deploy:

- needs build; GitHub Environment approval for prod;
- SSH as `deploy@<droplet-ip>` using the CI deploy key (stored only in GitHub
  secrets; pin the host key);
- pipe `S3_BUCKET`, `S3_REGION`, `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY` over
  stdin to `configure-env`, then run `deploy <sha>`;
- host downloads `releases/<sha>.tar.gz` from S3 using the existing poller
  credentials/`awscli`, verifies the checksum, extracts to
  `/opt/septa/releases/<sha>`, runs `uv sync --frozen`, smoke-tests imports,
  atomically flips `/opt/septa/current`, and keeps the newest 5 releases;
- no timer restart; the next tick uses the new symlink;
- CI checks the public `current.json` URL for a newer `Last-Modified`/`updated_at`
  and fails on timeout;
- rollback = redeploy the previous SHA.

Add the S3 `releases/` prefix/lifecycle and a GitHub OIDC role scoped to
`releases/*` (or a dedicated static key) to the existing AWS infra. Use a GitHub
Environment `production` approval; trust the OIDC subject
`repo:imaus10/deviated-septa:environment:production` with audience
`sts.amazonaws.com`, and allow only `s3:PutObject` on
`arn:aws:s3:::deviated-septa-prod/releases/*`. Add a `releases/` lifecycle expiry
(e.g. 90 days) and abort incomplete multipart uploads. No SSM/CodeDeploy/ECS.
Frontend deploy workflow is unaffected.

Required GitHub configuration:

- `AWS_DEPLOY_ROLE_ARN` (variable/secret)
- `S3_BUCKET=deviated-septa-prod` (variable)
- `S3_REGION` (variable, default `us-east-1`)
- `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` (secrets; existing poller IAM user)
- `DO_DEPLOY_HOST` (secret)
- `DO_DEPLOY_SSH_PRIVATE_KEY` (secret; dedicated CI key, **not** the laptop root key)
- `DO_DEPLOY_KNOWN_HOSTS` (secret; pinned host key)

The OIDC role only uploads `releases/*`; the host S3 credentials are injected
separately and never placed in Terraform or cloud-init.

Test the workflow via `workflow_dispatch` before relying on push-to-main deploys.
Root SSH from the laptop stays separate and must not be stored in GitHub.

### 5. Pilot + cutover

1. Cloud-init prepares the host with no secrets. For dev pilot, configure a dev env
   (manual `configure-env` or a dev GitHub environment) and deploy a release; run
   against the dev bucket and compare `current.json` with the Pi over several cycles.
   The new split code has not run in production; rehearse before cutover.
2. At cutover, briefly stop the Pi cron/poller and wait for the in-flight process.
   Consider pausing `wifi-watchdog` so it cannot reboot the Pi during transfer.
   Snapshot `observations.db` with the Pi venv Python
   `sqlite3.Connection.backup()` (there is no `sqlite3` CLI), copy the state files
   and GTFS data, and exclude `state/archive/` scratch. The Pi has only ~2.5 GB
   free, so stream/compress rather than keeping multiple full copies.
3. On the new box, stop pilot timers, remove the old `observations.db*`/`static.db*`,
   install the Pi snapshot, verify `PRAGMA quick_check` and row counts/dates, then
   run one manual poll and one manual archiver pass.
4. Ensure the host env points at prod via the production `configure-env`, then run
   `activate` (or `systemctl enable --now`) and verify prod S3 `public/current.json`
   freshness. Do not run `restore_state` after copying the Pi state; it is the DR
   path, not the cutover path.
5. Keep the Pi cron disabled only for immediate cutover rollback. **The Pi snapshot
   is not a long-term backup**; a failure days later needs a live-state backup
   (SQLite online backup + state files to S3) and/or current-day daily support.
   Enable DO backups and add stale-data monitoring/log rotation after stabilization.

## Deferred / explicitly excluded

- Lambda, EFS, Fargate, ECS, CodeDeploy, Docker/ECR, EC2/EBS/SSM/AL2023.
- Fail2ban.
- Unit-file update mechanism (handle when a timer actually needs changing).
- DuckDB / parquet rollup rewrites; any rollup optimization (premature — upsert
  dominates, and the current week path reads pre-aggregated JSON).
- Any changes to the frontend or S3 layout.
- **Deferred (revisit after cutover):** live-state backup / current-day restore gap.
  `refresh_daily_chronicle()` skips `current_service_date`, archives only cover
  elapsed dates, and `restore_state` does not read `public/current.json`. Decide
  whether to add backup/current-day recovery or explicitly accept the risk.

## Future idea: shrink the live store window

The store currently keeps **7 service dates** (~5M rows, ~1 GB). Since `week` already
reads prior dates from the finalized `daily/*.json` files and `all` reads the baseline,
the hot store arguably only needs the current date plus a small straggler buffer
(~1–2 dates). That would cut the DB to ~150–350 MB, reducing memory pressure (the
archive spike becomes survivable on 1 GB), local disk usage, and the cost of store-wide
scans like `service_date_stats()`. It would not change the upsert path (per-row index
maintenance dominates) and would require the archiver to finalize dailies promptly
plus a validated straggler policy — so this is a separate investigation, not part of
this migration.

## Addendum: snapshot/prune contention on the 1 GB host

**Outcome (2026-12-22).** Resolved. Two issues compounded: the old batch
`DELETE ... IN (SELECT ... LIMIT)` planned a full scan per batch, and the old PK
scattered each service date across the B-tree. Adaptive pruning + the 58min
timeout and snapshot dedupe shipped first but did not stop lockouts; the
point-delete hotfix (`b60f5c7`) fixed the DELETE plan. Draining was still slow,
so the PK was migrated offline (`scripts/migrate_observations_pk.py`: 4.59M rows,
VACUUM `1.7G → ~823MB`). Poller cycles returned to `10–13s`, archiver passes to
`~12s`, and lockouts stopped.

**Window shrink not needed.** A local 2×2 benchmark (old/new PK × 7/3 dates)
showed the PK migration gave the material read/snapshot speedup; shrinking the
window mostly reduced row count without fixing per-row access cost, while adding
prune/restore/daily complexity. Keep the 7-date raw window.

**Not done.** `Nice=10`/`IOSchedulingClass=idle` and SQLite pragmas were left
unchanged.
