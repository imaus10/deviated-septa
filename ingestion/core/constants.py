"""Shared constants for the ingestion pipeline — single source of truth."""

from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")

# S3 prefix for hourly current/unarchived snapshots.
SNAPSHOT_PREFIX = "state/snapshot/"

# On-time window: delay < -60s is early, delay > 300s is late.
EARLY_TOLERANCE_SECONDS = -60
LATE_TOLERANCE_SECONDS = 300

# Rollup count keys, in output order. Order here matches the totals dict
# shape so JSON output is stable.
CATEGORY_COUNT_KEYS = ("on_time_count", "early_count", "late_count")

# Bus + trolley scope (0 = trolley, 3 = bus, 11 = trolleybus 59/66/75).
ROUTE_SCOPE_TYPES = {0, 3, 11}

# An elapsed service date is archived only once it has been absent from the
# feed for this long (minutes), so the overnight straggler tail is captured
# instead of freezing the archive at the midnight switchover.
ARCHIVE_QUIET_WINDOW_MINUTES = 60

# Rows deleted per committed transaction while draining an aged-out service
# date. A single DELETE of ~800K rows stalls the Pi's SD card and bloats the
# WAL, so the archiver drains one date in bounded batches. The batch size is a
# storage-tuning knob, not a per-run cap: the archiver keeps going until the
# date is empty. Too large -> long writer-lock hold; too small -> more commits.
PRUNE_DELETE_CHUNK = 20_000

# Yield between delete batches so the poller can acquire SQLite's writer lock.
# This adds only a few seconds across a full ~800K-row drain.
PRUNE_BATCH_PAUSE_SECONDS = 0.05
