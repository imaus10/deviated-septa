"""Shared constants for the ingestion pipeline — single source of truth."""

from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
AWS_REGION = "us-east-1"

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

# Prune drain tuning. A single DELETE of ~800K rows stalls the host and bloats
# the WAL, so the archiver drains an aged-out date in committed batches. The
# batch size adapts to hit PRUNE_TXN_SECONDS: it halves/doubles per batch so
# each DELETE transaction stays short enough that a waiting poller (60s busy
# timeout) can take the writer lock, regardless of host I/O speed. The seed is
# small so the first transaction can't hold the lock for long on a slow card.
PRUNE_TXN_SECONDS = 1.5
PRUNE_DELETE_CHUNK = 500

# Yield between delete batches so a waiting poller can acquire the writer lock.
PRUNE_BATCH_PAUSE_SECONDS = 0.1
