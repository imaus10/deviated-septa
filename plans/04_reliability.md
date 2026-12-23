# Reliability Monitoring and Alerting

## Decisions

- **Email only** to `alert_email` via SNS and DigitalOcean alerts.
- **Prod-only CloudWatch** custom metrics + alarms + SNS topic (no Lambda, no
  third-party witness, no inbound port). Host publishes with the existing poller
  IAM credentials.
- **Part 2 is observe-first:** publish quality metrics/state and run a read-only
  daily audit; calibrate thresholds ~1 week before enabling statistical alarms.
- Keep total custom metrics <= 10, no per-route/per-trip dimensions (free tier).
- Out of scope: Plan 02 `poller/integrity.py` tiers, schedule-to-feed
  completeness (Plan 02 T3.10/Phase 4), store-window shrinking, deploy-time
  systemd unit sync.

## Part 1 — Failure notification

Coverage:
- `OnFailure=septa-notify@%n` on poller/archiver/audit (`[Unit]`
  section): non-zero exit, timeout, OOM, import failures.
- CloudWatch missing-data alarms (`treat_missing_data = breaching`): host down,
  timer disabled, silent stall, S3 upload/creds broken, `FeedUnavailable` skip.
- DO monitoring alerts: disk > 80%, memory > 90% (10m window).
- `FeedAgeSeconds` alarm: HTTP 200 but frozen/stale feed (`notBreaching` on
  missing data so a failed fetch only triggers the heartbeat alarm).

### 1a. AWS (`infra/aws/monitoring.tf`, prod-gated `count = var.environment == "prod" ? 1 : 0`)

- `aws_sns_topic.alerts` = `deviated-septa-prod-alerts`.
- `aws_sns_topic_subscription.alerts_email` (protocol `email`,
  endpoint `var.alert_email`); confirm once after apply.
- Add prod-only `aws_iam_user_policy.septa_poller_monitoring`
  (`infra/aws/main.tf`) attached to `aws_iam_user.septa_poller`:
  - `sns:Publish` on the topic ARN (do not unconditionally reference
    `aws_sns_topic.alerts[0]` in dev).
  - `cloudwatch:PutMetricData` on `*` with
    `Condition.StringEquals["cloudwatch:namespace"] = "DeviatedSepta"`.
- `output "sns_topic_arn"` in `infra/aws/outputs.tf` using
  `try(aws_sns_topic.alerts[0].arn, "")`; set GitHub variable `SNS_TOPIC_ARN`.
- Alarms namespace `DeviatedSepta`, dimension `Environment=prod`,
  `alarm_actions` and `ok_actions` -> SNS topic:

| Alarm | Metric | Condition | Period | Eval | Missing | Fires |
|---|---|---|---|---|---|---|
| Poller stale | `PollerSuccess` | `Maximum < 1` | 300s | 2 | `breaching` | ~10–15 min |
| Poller slow | `CycleDurationSeconds` | `Maximum > 50` (calibrate) | 300s | 2 | `notBreaching` | ~5–10 min |
| Archiver stale | `ArchiverSuccess` | `Maximum < 1` | 3600s | 2 | `breaching` | ~2 h |
| Feed frozen | `FeedAgeSeconds` | `Average > 900` | 300s | 2 | `notBreaching` | ~10–15 min |

- Because missing data is breaching, the prod alarms enter ALARM after apply
  until metrics arrive. Leave the SNS email subscription unconfirmed until all
  alarms are OK (rollout step 5); pending subscriptions do not deliver those
  initial transitions and SNS deletes unconfirmed subscriptions after 48 hours.
- Keep poller runs under 60s with headroom: systemd will not start a second
  oneshot while one is active, so > 60s silently drops timer ticks (and ~50s
  risks skips from trigger jitter). Set the threshold from Phase 0 durations.

### 1b. Host notifications

`ingestion/core/notify.py`:
- `publish(subject, body)` via boto3 SNS using explicit `S3_ACCESS_KEY_ID` /
  `S3_SECRET_ACCESS_KEY` (never default chain), fixed region `us-east-1`, topic
  `SNS_TOPIC_ARN`.
- Best-effort: warn and swallow errors; never break a cycle.

`ingestion/scripts/notify_failure.py`:
- `--unit <name>` (accept with or without `.service`). When triggered by
  `OnFailure=` on systemd >=251, use `$MONITOR_INVOCATION_ID` to scope the
  journal to the failed run (`journalctl -n 60 --no-pager INVOCATION_ID=<id> +
  _SYSTEMD_INVOCATION_ID=<id>`) and `$MONITOR_SERVICE_RESULT` /
  `$MONITOR_EXIT_CODE` / `$MONITOR_EXIT_STATUS` for the result. Fall back to
  `systemctl show <unit>` and `journalctl -u <unit>` when the monitor
  environment is absent (manual invocation or older systemd). Include hostname,
  timestamp, bucket/env, unit, and invocation ID when known. Avoid
  `journalctl --invocation=` (systemd 257+).
- Subject `[deviated-septa-<env>] failure: <unit>`; `core.notify.publish`
  defensively truncates SNS subjects to 100 chars. Body truncated to 12,000 chars.

`infra/digitalocean/systemd/septa-notify@.service`: `Type=oneshot`, `User=root`,
`WorkingDirectory=/opt/septa/current/ingestion`, `EnvironmentFile=/etc/septa/septa.env`,
`Environment=SEPTA_STATE_DIR=/var/lib/septa/state`,
`ExecStart=.../.venv/bin/python .../scripts/notify_failure.py --unit %i`; no
`OnFailure=` on the notifier. Add `OnFailure=septa-notify@%n` to the `[Unit]`
of poller, archiver, and audit services.

### 1c. Metrics and heartbeats

`ingestion/core/metrics.py`:
- Batch all metric points for one cycle into one `PutMetricData` call; explicit
  creds/region as above; namespace `DeviatedSepta`; dimension `Environment`
  from `S3_BUCKET` (`deviated-septa-prod` -> `prod`).
- Best-effort: warn on failure; missing metric data is itself the signal. Skip
  SNS when `SNS_TOPIC_ARN` unset (warn).

`ingestion/poller/main.py`:
- Capture the currently ignored `s3.upload("public/current.json", ...)` return
  (`main.py:215-216`).
- Publish `PollerSuccess=1` (plus Part 2 metrics) only when current.json upload
  succeeds and `save_state` completes. `FeedUnavailable`, failed upload, or
  exception publish no success point.
- Write/upload `state/heartbeat.json` only on completed outcomes (`ok`,
  `upload_failed`, `feed_unavailable`) with fields:
  `ts`, `service_date`, `status`, `rows`, `active_trips`, `in_scope_trips`,
  `matched_trips`, `feed_age_seconds`, `duration_seconds`. Unexpected exceptions
  leave the previous heartbeat stale and propagate via non-zero exit/`OnFailure`.

`ingestion/archiver/main.py`:
- Success = reached the end with `archive_ok` True (empty store and
  blocked-prune early exits are normal); archive failure/exceptions do not
  publish success.
- On success publish `ArchiverSuccess=1` (no archiver heartbeat file; the metric
  is the alert signal).
- `_backup_snapshots()` stays best-effort: its failures warn but do not gate
  `ArchiverSuccess`.
- Refactor `main()` into `_run()` + wrapper if needed for outcome tracking.

### 1d. DigitalOcean resource alerts

- Add required `variable "alert_email"` to `infra/digitalocean/variables.tf`.
- Add `infra/digitalocean/alerts.tf`:
  - `digitalocean_monitor_alert.disk`: type
    `v1/insights/droplet/disk_utilization_percent`, `compare = "GreaterThan"`,
    `value = 80`, `window = "10m"`,
    `entities = [digitalocean_droplet.poller.id]`,
    `alerts { email = [var.alert_email] }`.
  - `digitalocean_monitor_alert.memory`: type
    `v1/insights/droplet/memory_utilization_percent`, `value = 90`, same
    compare/window/entities/email.
- `monitoring` is already enabled via `var.enable_monitoring` (default true).
- `digitalocean_droplet.poller` has `lifecycle { ignore_changes = [user_data] }`.
  `user_data` is `ForceNew` in the DO provider because cloud-init cannot be
  updated on an existing droplet. Cloud-init changes therefore apply to newly
  created droplets, while existing hosts receive changes through host prep. A
  replacement caused by another attribute still uses the current `user_data`.
- Apply with `-var alert_email=...`; verify the plan adds only the two alerts and
  does not replace the droplet.

### 1e. Env, workflow, host rollout

- `infra/digitalocean/bin/septa-configure-env`: allow `SNS_TOPIC_ARN` and
  validate SNS ARN shape.
- `.github/workflows/deploy-poller.yml`: inject `SNS_TOPIC_ARN` from repo
  variables in the `configure-env` step.
- Ordering: updated host `septa-configure-env` must be installed before the
  workflow sends the new key.
- Host prep (Part 1): root-install updated `/usr/local/sbin/septa-configure-env`,
  `septa-activate`, and `septa-deploy` (`0755`), plus updated
  `septa-poller.service`, `septa-archiver.service`, and new
  `septa-notify@.service` under `/etc/systemd/system` (`0644`); run
  `systemctl daemon-reload`. Do not stop, start, enable, or disable timers.
  Updated scripts must be installed before the workflow sends `SNS_TOPIC_ARN`.
- Rebuilt hosts: update `bootstrap.sh` (`SYSTEMD_UNITS` + install list),
  `cloud-init.yaml.tftpl`, and `infra/digitalocean/main.tf` locals. The DO
  droplet keeps `lifecycle { ignore_changes = [user_data] }` so first-boot file
  edits do not replace existing droplets.
- `septa-audit.service` and `septa-audit.timer` belong to the deferred Part 2
  rollout, not this host-prep step.

## Part 2 — Data quality

Signals:
- Coverage ratio: in-scope matched / in-scope active trips.
- Reason split: `unmapped`, `static_miss`, `no_updates`, `canceled`.
- `FeedAgeSeconds`; cycle/daily row volume; distinct routes/stops; category mix
  and delay sanity; ledger invariants.

### Cycle metrics (same batched `PutMetricData` call)

| Metric | Definition |
|---|---|
| `PollerSuccess` | 1 when cycle completes and `current.json` upload succeeds |
| `FeedAgeSeconds` | now - `feed.header.timestamp` |
| `CoverageRatio` | matched in-scope trips / in-scope active trips |
| `InScopeTrips` | non-canceled active trips where `static.route_for_trip` is non-None |
| `CoverageGapTrips` | in-scope active trips with no matched observation |
| `RowsExtracted` | observation rows extracted this cycle |
| `CycleDurationSeconds` | full `main()` wall time including upload |
| `ArchiverSuccess` | 1 when archiver pass completes with `archive_ok` |

Implementation:
- Denominate coverage on in-scope non-canceled trips only; `route_for_trip` is
  already route_type-scoped (0/3/11).
- `extract_observations` currently skips missing static rows/empty arrivals
  silently (`gtfs_rt.py:140-147`); extend it to return skip diagnostics (or take
  a stats dict) for `unmapped`, `static_miss`, `no_updates`, `canceled`.
  Persist counts in `state/heartbeat.json` and `state/quality/<sd>.json`.
- `state/quality/<sd>.json`: per-day cycle count, totals, reason counts,
  feed-age min/max, duration max/avg; upload best-effort.
- Add a lifecycle rule expiring `state/quality/` after 90 days
  (`state/audit-report.json` is one overwritten key).
- Skip publishing `FeedAgeSeconds` when `feed.header.timestamp <= 0`.
- Coverage computation is read-only: do not change row selection or the daily
  JSON shape (`service_date`, `updated_at`, `as_of_poll`, `routes`, `stops`).
- Hard `FeedAgeSeconds > 900` alarm (2 x 5-min periods, missing = not breaching).

### Daily audit — `ingestion/scripts/audit_ledger.py` (read-only)

Run by `septa-audit.timer` daily at `07:00 America/New_York`:
- Freshness: local and S3 poller heartbeat age (<= 15m); archiver freshness is
  covered by the `ArchiverSuccess` alarm; current service date and last poll vs
  wall-clock.
- Daily chronicle: gaps in recent `state/daily/<sd>.json`; non-zero totals;
  totals vs trailing 7-day and same-weekday median; distinct routes/stops vs
  trailing; internal sums (routes = stops = total observations; category counts
  sum to total).
- Ledger: for elapsed dates archive exists and footer row count == daily total;
  missing archive after quiet window; baseline present and vs Σ dailies; registry
  counts; report `state/integrity_error.json` if present.
- Category/delay sanity: late/on-time/early mix, mean delay, absurd delays
  (`|delay| > 1h`) vs trailing.
- Output `state/audit-report.json` (best-effort upload); SNS email only on
  anomaly by default. Exit 0 after successful run (anomaly or not); exit
  non-zero only if the audit crashes so `OnFailure` reports it.
- Alerting: P1 immediate for hard invariants/freshness (frozen feed, coverage
  collapse, archive != daily, date gap, baseline drift); P2 daily digest for
  statistical drift. One email per active issue + recovery (small cooldown state
  file) for audit alerts.

`septa-audit.service` + `septa-audit.timer`:
- Oneshot root service matching poller/archiver env/paths, `MemoryMax=512M`,
  `TimeoutStartSec=30min`, `OnFailure=septa-notify@%n`.
- Timer `OnCalendar=*-*-* 07:00:00 America/New_York`, `Persistent=true` (systemd
  default is false — set explicitly).

Signals come from the poller (only it has feed/static context); deep ledger
checks run in `audit_ledger.py` (needs pyarrow). Baselines use trailing ~14
service-date dailies/quality files, no new database. Do not add per-reason
CloudWatch dimensions.

### Phasing

- **Phase 0 — calibrate (~1 week):** publish metrics/state files, no statistical
  alarms.
- **Phase 1 — cycle health:** in-scope counts, reason split, rows, feed age,
  duration; heartbeat/quality files; feed-age and slow-poller alarms; calibrated
  quality alarms.
- **Phase 2:** `audit_ledger.py` daily timer, drift checks, report, anomaly email.
- **Phase 3 (deferred):** Plan 02 integrity invariants/quarantine.
- **Phase 4 (optional):** schedule-to-feed completeness (`service_id` +
  calendar).

## Tests

- `core/notify`, `core/metrics`: explicit creds/region, swallowed SNS failures,
  metric batch namespace/dimension/shape, missing `SNS_TOPIC_ARN`.
- Poller: heartbeats for `ok`, `upload_failed`, and `feed_unavailable`; none on
  unexpected exception; no success metric on `FeedUnavailable`/upload
  failure/exception; upload return captured; in-scope
  coverage excludes rail and canceled; reason counters; quality accumulation
  including duration max/avg; `CycleDurationSeconds` covers full run;
  `timestamp <= 0` guard.
- Archiver: `ArchiverSuccess` metric on normal pass and no-observations early
  return; none on archive failure/exception; snapshot failure does not gate
  success.
- `notify_failure.py`: invocation-scoped monitor result/journal and fallback
  systemctl/journalctl, `.service` normalization, truncation (mock subprocess).
- DO bootstrap/cloud-init smoke (throwaway Ubuntu 24.04 DO droplet in a separate
  scratch state, no production env/secrets; pass `-var enable_backups=false`):
  `bash -n` changed shell scripts;
  `cloud-init status --wait --long` succeeds; updated scripts are installed
  executable; units are present; `systemd-analyze verify` passes; and
  `septa-configure-env` accepts dummy valid values. Destroy the droplet afterward.
- `audit_ledger.py` (Part 2): fixtures for date gap, archive-vs-daily mismatch,
  volume drop, route disappearance, daily sum mismatch; SNS only on anomaly;
  crash exits non-zero, anomaly exits 0.
- Run `uv run pytest` in `ingestion/`.

## Rollout order (Part 1)

Part 2 deployment (`septa-audit.service`/`.timer`, quality/audit metrics, and
calibrated statistical alarms) is deferred until after Part 1 observation and is
not part of this rollout.

### Preflight

- Commit changes locally, leaving unrelated dirty files such as `readme.md`
  alone. Do not push yet: pushing an `ingestion/**` change to `main` triggers the
  deploy workflow.
- Run `uv run pytest -q` in `ingestion/`; `bash -n` on changed DO scripts;
  `tofu validate` in `infra/aws/` and `infra/digitalocean/`.
- Verify the AWS dev plan is a no-op.
- Verify the DO prod plan with `alert_email` and `enable_backups=false` adds the
  two monitor alerts and changes only the droplet's `backups` setting
  (`2 to add, 1 to change, 0 to destroy`); no droplet replacement. Record the
  current droplet ID.
- Complete the throwaway DO bootstrap/cloud-init smoke test above.

### Steps

1. **Host prep:** root-install updated `/usr/local/sbin/septa-configure-env`,
   `septa-activate`, and `septa-deploy` (`0755`), plus updated
   `/etc/systemd/system/septa-poller.service`, `septa-archiver.service`, and new
   `septa-notify@.service` (`0644`); run `systemctl daemon-reload`. Do not start,
   stop, enable, or disable timers. Verify `systemctl cat septa-poller.service`
   shows `OnFailure=septa-notify@%n`. Updated scripts must be installed before
   step 4 sends `SNS_TOPIC_ARN`.

2. **AWS prod apply:** from `infra/aws/`:
   ```bash
   tofu apply -state=terraform-prod.tfstate -var environment=prod \
     -var-file=terraform.tfvars
   ```
   Capture `sns_topic_arn`. Verify the SNS topic, email subscription, poller
   monitoring policy, and four alarms exist. Leave the email subscription
   pending/unconfirmed: alarms enter ALARM until metrics arrive, and pending
   subscriptions receive no email.

3. **DO apply:** from `infra/digitalocean/`, apply with `-var alert_email=...`
   and `-var enable_backups=false` (weekly backups are intentionally off; the
   droplet is rebuilt from cloud-init + S3, so a week-stale disk backup is not
   worth the ~20% cost). Verify the plan adds the two alerts and changes only
   `backups = true -> false`, with no droplet replacement; the droplet ID stays
   the same and both monitor alerts exist.

4. **GitHub and deploy:** set repository variable `SNS_TOPIC_ARN`. Push to
   `main` (auto-triggers because `ingestion/**` changed) or run
   `workflow_dispatch`, then verify CI succeeds,
   `/etc/septa/septa.env` contains `SNS_TOPIC_ARN` with mode `0600`,
   `/opt/septa/current` points to the new SHA, and poller/archiver timers remain
   enabled.

5. **Wait for metrics/alarms, then confirm SNS:** verify `PollerSuccess`,
   `CycleDurationSeconds`, and `FeedAgeSeconds` appear in namespace
   `DeviatedSepta` with dimension `Environment=prod`, and wait for the next
   hourly `ArchiverSuccess`. Use `aws cloudwatch describe-alarms` to wait until
   all four alarms are OK; archiver stale can take ~2 hours to settle. Then
   confirm the SNS email subscription (unconfirmed subscriptions are deleted by
   SNS after 48 hours). Initial ALARM transitions were not delivered to the
   pending address.

6. **End-to-end notification checks:**
   - Create `/run/systemd/system/septa-failtest.service`:
     ```ini
     [Unit]
     Description=SEPTA failure notification smoke test
     OnFailure=septa-notify@%n

     [Service]
     Type=oneshot
     ExecStart=/opt/septa/current/ingestion/.venv/bin/python -c 'print("septa-failtest-marker"); raise RuntimeError("septa-failtest")'
     ```
     Run `systemctl daemon-reload`, start it expecting failure, and verify the
     email subject is `[deviated-septa-prod] failure: septa-failtest`, the body
     contains `Invocation:`, the failed systemd result, and the unique marker /
     traceback from that invocation. Remove the unit and daemon-reload.
   - Exercise CloudWatch delivery with
     `aws cloudwatch set-alarm-state` on `deviated-septa-prod-poller-stale`
     (ALARM, then verify email/recovery).
   - Optionally start `septa-notify@septa-poller.service` to exercise the manual
     fallback path.
   - Verify both DO monitor alerts exist in the DigitalOcean dashboard/API.

7. **Observe and rollback:** watch several poller cycles, the next archiver run,
   `state/heartbeat.json`, and alarm states. Before redeploying an older SHA,
   disable CloudWatch alarm actions because the old release will not publish the
   new metrics; DO resource alerts can remain. Start Part 2 only after this
   observation period, in a separate rollout.
