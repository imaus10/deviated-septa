## Full plan — all of Tiers 0–3

**Tier 0 — kill the class of bug**
- **T0.1** Enable S3 versioning on **prod only** (`count = var.environment == "prod" ? 1 : 0`), with a lifecycle rule: noncurrent versions expire after 30 days, `public/current.json` noncurrent after 1 day. Every prod overwrite becomes reversible; dev stays scratch with no versioning and no plan drift.
- **T0.2** `poller/integrity.py` — checked daily loader plus `check_day(archive_meta, daily, store_count, max_poll)` and `check_daily_totals(daily)`. Validates `num_rows == Σ routes.total_observations`, `Σ routes == Σ stops`, and `Σ category counts == total` per entity. A data mismatch **quarantines only the offending date and keeps publishing** — no exception, so `current.json` still uploads; unexpected I/O errors still propagate. Malformed daily JSON quarantines as `daily_unreadable` instead of crashing the cycle; a stale `daily.as_of_poll` defers the comparison. No self-heal: repair is manual from the versioned S3 daily or `backfill_daily.py`.
  - `_archive_elapsed_dates` (`main.py:66-129`): retain the existing skips for `max_poll <= archived_poll`, unreadable footer, and `store_count < archived_rows` (mid-drain). Then compare against the authoritative daily:
    - no archive, `store_count < daily_total` → quarantine (refuse a short first archive); otherwise write it.
    - `archived_rows == daily_total` → normal re-archive.
    - `archived_rows < daily_total`, `store_count >= daily_total` → repair from the full store; log the repair.
    - `archived_rows < daily_total`, `store_count < daily_total` → quarantine (refuse to overwrite with an incomplete store).
    - `archived_rows > daily_total` → quarantine (archive unexpectedly large).
  - Staleness guard: skip the daily comparison when `daily.as_of_poll < max_poll`, because `refresh_daily_chronicle` runs at `main.py:295`, after archiving at `main.py:283`. Rely on the existing store/archive guard that cycle and re-check once the daily catches up.
  - `prune_window` (`rollup.py:148-195`): validate the daily's internal totals before folding. On failure, quarantine, log loudly, and **stop folding at that date** so `baseline.max_service_date` never jumps past it. Older already-folded dates stay folded; that date and every newer aged-out date remain in the store. The rest of the cycle still publishes.
  - Quarantine writes `state/integrity_error.json` atomically (`{"updated_at": ..., "issues": {"<sd>": {"reason": ..., counts..., "as_of_poll": ...}}}`), logs loudly, skips only that date's archive, and stops folding at that date while the rest of the cycle continues. `refresh_daily_chronicle` uses the checked loader + totals validation and skips quarantined dates, so it cannot launder a bad daily from store rows; its `record_issue_once` never overwrites an existing archive reason. A successful archive upload clears the marker; a successful fold clears only `daily_*` reasons, leaving archive reasons for the archive path. File is deleted when the last issue clears. Quarantined raw archives never reach `week` or `all`, which source from dailies (`rollup.py:179-182`, `rollup.py:310-317`); the verified S3 daily survives the local unlink, as with `2026-09-08` today.

**Tier 1 — close the silent paths**
- **T1.3** Atomic static import: build `static.db.building` with a `meta(complete, row_counts, last_modified)` row, then `os.replace`. `open_local()` validates `meta.complete` and re-imports if missing/mismatched.
- **T1.4** Log + marker on in-scope static misses; **do not abort** the cycle. Count only trips where `static.route_for_trip()` is non-None (i.e. genuinely bus/trolley), since rail trips account for the normal ~58% skip rate and would swamp a raw threshold. An unmapped trip is already dropped at `gtfs_rt.py:140-142` (`static.stop_time()` returns `None`) and again at `main.py:229-231`, so no delay is computed and no bad row is written — it simply contributes nothing that poll. Flag it via `integrity_error.json` so a persistent static/feed mismatch is visible without freezing the dashboard.
- **T1.5** `_existing_registry`: distinguish 404 from all other errors; propagate non-404. Plus a defensive assertion in `build_registries` that no existing row disappears.

**Tier 2 — make deletion safe**
- **T2.6** `prune_window` returns `drained_dates` instead of unlinking. `main`: save baseline → upload baseline + drained dailies → **then** unlink.
- **T2.7** `s3.upload(..., verify=True)` — `head_object` `ContentLength` plus parquet footer `num_rows`/`as_of_poll` re-read. Gate every `unlink()` on it.
- **T2.8** Corrupt state must never be silently replaced with defaults.
  - `load_baseline`: raise on parse failure — keep the hard abort. Local is written before upload (`main.py:289-290`) and uploads are best-effort (`s3.py:111-125`), so S3 can lag by the newest folded dates whose local dailies were already unlinked at drain (`rollup.py:188-191`). An inline S3 fallback would undercount `all`; recovery stays with `restore_state.py:319-387`, which rebuilds the baseline from scratch with per-date accounting.
  - `load_daily`: no automatic store rebuild — a partially drained store would launder a short daily into a valid-looking one (the `2026-09-08` failure mode). Keep `load_daily` strict for callers that do not use T0.2's checked loader. Malformed/unvalidated dailies are quarantined by T0.2; repair is manual from the versioned S3 daily or `backfill_daily.py`.

**Tier 3 — recovery + observability**
- **T3.9** `restore_state.py`: don't wipe `observations.db`/baseline until S3 enumeration + a probe read succeed; apply `backfill_daily`'s short-archive guard to `_fold_from_local_daily`; extract a shared `publish_current()` so the poller and restore both emit gzip.
- **T3.10** `scripts/audit_ledger.py` (read-only): date gaps, archive-vs-daily mismatches, baseline-vs-Σdailies drift, registry row counts, staleness, and active quarantines from `state/integrity_error.json`; daily cron, non-zero on anomaly. Plus `state/heartbeat.json` written each successful cycle.
- **T3.11** Integration test pinning pyarrow's `FileNotFoundError`-on-404 vs error-on-5xx behavior (moto/localstack), since the current guards only have mock coverage.

**Tests** across all four tiers: mismatch quarantines the date and still publishes `current.json`, full-store mismatch repairs the archive, stale daily defers the check, unmapped static trips are logged with no bad row, malformed daily quarantines and stops folding without any rebuild, corrupt baseline aborts, verify failure retains local file, registry read failure aborts, incomplete `meta` triggers re-import, fold performs no unlink, restore wipes only after a successful read, short local daily refused, both writers produce gzip.

## Verification & deployment

**Verification layers beyond unit tests** (dev bucket `deviated-septa-dev` is approved as scratch for Mac shadow cycles and Pi staging):
1. **Fixture replay on the Mac** — real pyarrow plus real S3 *reads*, no writes. Replay `2026-09-08` (short archive + correct daily) and `2026-09-09` (reconciled) through `check_day`; inject malformed daily/baseline JSON, partial `static.db`, mid-drain store, stale daily, and failed upload. Assert the quarantine marker, that `current.json` still publishes, that folding stops at the bad date, and that no local file is unlinked.
2. **Shadow cycle on the Mac** — copy `ingestion/` + `data/` (26 MB) to a scratch dir; `STATE_DIR` is derived from the module path (`main.py:47-50`), so state is isolated. Seed a small 7-date state fixture (or copy live state). Export `.env.dev` vars explicitly before running — root `.env` is prod, and `load_dotenv` won't override exported vars. Run `uv run python -m poller.main` against the real SEPTA feed; inspect logs, parquet footers, JSON, and checksums. Only dev S3 is written.
3. **Pi staging smoke** — rsync code + tests into `~/deviated-septa-staging/ingestion/` (exclude `state/`, `data/`, `.env*`), copy `data/` and seed a small state fixture, supply `.env.dev` in staging only. Run one manual cycle, compare its `current.json` with live, and check timing/RSS. No cron change.

**Pi facts:** SSH via `plant1.local` (Tailscale IP times out); `rsync` present; `uv 0.9.28`, Python 3.13.5; 3.4 GB free; `state/` 1.3 GB, `data/` 26 MB. Pi HEAD `f63fdb9` has 8 modified poller files, but 7 are already byte-identical to local HEAD `131f83b`; only `s3.py` differs — Pi has the `content_encoding` patch, local is a strict superset adding `read_json()`. Pi can fetch `origin` (`HEAD = 131f83b`), so a fast-forward pull works.

**Infra apply (T0.1):** prod only — `tofu apply -state=terraform-prod.tfstate -var environment=prod -var-file=terraform.tfvars -input=false` from `infra/aws/`, then verify with `aws s3api get-bucket-versioning` and `get-bucket-lifecycle-configuration`. Dev plans must report no changes. `terraform*.tfstate*` are gitignored/local-only, so nothing state-related is committed.

**Pre-commit transfer:** `rsync -a --checksum --dry-run` Mac → Pi staging first, verify the file list, then sync. Transfer code, tests, and new `poller/integrity.py` only — never `state/`, `data/`, or `.env*`.

**Live deploy after the staging smoke passes:**
1. Commit + push from the Mac.
2. On the Pi, tar `ingestion/poller/*.py` plus the `.bak` files into `~/poller-backup-<date>.tar.gz`.
3. Under `flock -n /tmp/poller.lock`: `git checkout -- ingestion/poller/*.py`, then `git pull --ff-only origin main`. The `.bak` files are untracked and don't block it; discarding Pi's tracked edits is safe because local HEAD contains the `s3.py` patch.
4. Verify `sha256sum` against the Mac, run `uv sync --extra dev` + `uv run pytest`, then one manual cycle; inspect `/tmp/poller.log`. Cron needs no edit.
5. Rollback: restore the backup tar (and optionally `git reset --hard f63fdb9` to realign HEAD). Direct rsync into the live directory is the fallback only if the Pi can't fetch.

**Out of scope:** the Pi-vs-local code comparison for the recovery scripts, and alerting delivery. Markers, logs, `audit_ledger.py`, and the heartbeat are passive signals to wire up later.
