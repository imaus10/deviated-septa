import json
from datetime import datetime, timezone

import pytest

import archiver.main as archiver
from core.constants import PRUNE_DELETE_CHUNK
from core.state import ObservationsDB


def _row(service_date, day=1, trip_id="T1", poll_timestamp=None):
    poll_timestamp = poll_timestamp or datetime(
        2026, 8, day, 8, 0, tzinfo=timezone.utc
    )
    return {
        "trip_id": trip_id,
        "stop_sequence": 1,
        "service_date": service_date,
        "route_id": "42",
        "stop_id": "S1",
        "delay_seconds": 10,
        "category": "on_time",
        "vehicle_id": None,
        "predicted_time": poll_timestamp,
        "poll_timestamp": poll_timestamp,
    }


def _db_with_days(tmp_path, days, name="obs.db"):
    db = ObservationsDB(tmp_path / name)
    for service_date in days:
        db.upsert(
            [_row(service_date, day=int(service_date.split("-")[2]))]
        )
    return db


def _patch_s3(monkeypatch, tmp_path):
    monkeypatch.setenv("S3_BUCKET", "deviated-septa-dev")
    monkeypatch.setattr(archiver, "STATE_DIR", tmp_path)
    monkeypatch.setattr(archiver.s3, "filesystem", lambda: None)


def _staged_writer(tmp_path, written):
    def fake_write(rows, obs_dir, **kw):
        p = tmp_path / "staged.parquet"
        p.write_bytes(b"data")
        written.append((rows, obs_dir, kw.get("as_of_poll")))
        return p

    return fake_write


def test_archives_all_elapsed_dates_and_deletes_local(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-28", "2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == [
        "archive/observations/2026-08-28.parquet",
        "archive/observations/2026-08-29.parquet",
    ]
    assert len(written) == 2
    assert all(as_of is not None for _, _, as_of in written)
    assert not (tmp_path / "staged.parquet").exists()


def test_skips_dates_already_archived_through(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-28", "2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io,
        "read_archive_meta",
        lambda path, filesystem=None: (10 ** 12, 1)
        if "2026-08-28.parquet" in path
        else (None, None),
    )
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == ["archive/observations/2026-08-29.parquet"]


def test_rearchives_when_store_advanced_past_archive(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io, "read_archive_meta", lambda *a, **k: (0, 1)
    )
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == ["archive/observations/2026-08-29.parquet"]


def test_rearchives_short_archive_when_poll_is_current(monkeypatch, tmp_path):
    db = ObservationsDB(tmp_path / "obs.db")
    db.upsert(
        [
            _row("2026-08-29", trip_id="T1"),
            _row("2026-08-29", trip_id="T2"),
        ]
    )
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io, "read_archive_meta", lambda *a, **k: (10 ** 12, 1)
    )
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == ["archive/observations/2026-08-29.parquet"]


def test_skips_rearchive_when_store_is_partial(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io, "read_archive_meta", lambda *a, **k: (0, 1000)
    )
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == []
    assert written == []


def test_footer_unreadable_aborts_pass(monkeypatch, tmp_path, capsys):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)

    def boom(*a, **k):
        raise TimeoutError("S3 timed out")

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", boom)
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is False

    assert uploaded == []
    assert written == []
    assert "refusing to overwrite" in capsys.readouterr().out


def test_archives_when_archive_absent_not_found(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    uploaded = []
    written = []

    _patch_s3(monkeypatch, tmp_path)

    def missing(*a, **k):
        raise FileNotFoundError("no such key")

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", missing)
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == ["archive/observations/2026-08-29.parquet"]


def test_no_archive_for_current_service_date(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    uploaded = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-29") is True

    assert uploaded == []


def test_no_archive_while_not_quiet(monkeypatch, tmp_path):
    db = ObservationsDB(tmp_path / "obs.db")
    db.upsert([_row("2026-08-29", poll_timestamp=datetime.now(timezone.utc))])
    uploaded = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is True

    assert uploaded == []


def test_upload_failure_returns_false_and_keeps_local(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-08-29"])
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(archiver.s3, "upload", lambda key, path, **meta: False)

    assert archiver._archive_elapsed_dates(db, "2026-08-30") is False
    assert (tmp_path / "staged.parquet").exists()


def _main_setup(monkeypatch, tmp_path, days, state_service_date):
    monkeypatch.setattr(archiver, "STATE_DIR", tmp_path)
    monkeypatch.setenv("S3_BUCKET", "deviated-septa-dev")
    monkeypatch.setattr(archiver.metrics, "put_metrics", lambda *a, **k: True)
    db = _db_with_days(tmp_path, days, name="observations.db")
    db.close()
    (tmp_path / "state.json").write_text(
        json.dumps({"service_date": state_service_date})
    )


def test_main_archives_before_prune_and_uses_archive_chunk(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-01", "2026-08-02", "2026-09-10"],
        "2026-09-10",
    )
    events = []

    monkeypatch.setattr(archiver.s3, "filesystem", lambda: None)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, [])
    )
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)

    def upload(key, path, **meta):
        events.append(("upload", key))
        return True

    def prune(db, state_dir, current_service_date, **kwargs):
        events.append(("prune", current_service_date, kwargs["delete_limit"]))
        return {}, False

    monkeypatch.setattr(archiver.s3, "upload", upload)
    monkeypatch.setattr(archiver, "prune_window", prune)
    monkeypatch.setattr(archiver, "refresh_daily_chronicle", lambda *a, **k: [])

    archiver.main()

    assert events == [
        ("upload", "archive/observations/2026-08-01.parquet"),
        ("upload", "archive/observations/2026-08-02.parquet"),
        ("prune", "2026-09-10", PRUNE_DELETE_CHUNK),
    ]


def test_main_skips_prune_when_archive_fails(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-01", "2026-09-10"],
        "2026-09-10",
    )
    published = []
    monkeypatch.setattr(
        archiver.metrics,
        "put_metrics",
        lambda values: published.append(values) or True,
    )
    monkeypatch.setattr(archiver, "_archive_elapsed_dates", lambda *a, **k: False)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    archiver.main()

    assert published == []


def test_main_skips_prune_when_aged_out_date_is_not_quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(archiver, "STATE_DIR", tmp_path)
    published = []
    monkeypatch.setattr(
        archiver.metrics,
        "put_metrics",
        lambda values: published.append(values) or True,
    )
    monkeypatch.setattr(archiver.s3, "upload", lambda *a, **k: True)
    db = ObservationsDB(tmp_path / "observations.db")
    db.upsert(
        [
            _row("2026-09-01", poll_timestamp=datetime.now(timezone.utc)),
            _row("2026-09-10", day=10),
        ]
    )
    db.close()
    (tmp_path / "state.json").write_text(
        json.dumps({"service_date": "2026-09-10"})
    )
    monkeypatch.setattr(archiver.s3, "filesystem", lambda: None)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    archiver.main()

    assert published == [{"ArchiverSuccess": 1}]


def test_main_uses_newest_store_date_when_state_is_stale(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-28", "2026-08-29"],
        "2026-08-28",
    )
    uploaded = []

    monkeypatch.setattr(archiver.s3, "filesystem", lambda: None)
    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", lambda *a, **k: (None, None))
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, [])
    )
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)

    def upload(key, path, **meta):
        uploaded.append(key)
        return True

    monkeypatch.setattr(archiver.s3, "upload", upload)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: ({}, False)
    )
    monkeypatch.setattr(archiver, "refresh_daily_chronicle", lambda *a, **k: [])

    archiver.main()

    assert uploaded == ["archive/observations/2026-08-28.parquet"]


def test_main_no_data_is_noop(monkeypatch, tmp_path):
    monkeypatch.setattr(archiver, "STATE_DIR", tmp_path)
    published = []
    uploaded = []
    monkeypatch.setattr(
        archiver.metrics,
        "put_metrics",
        lambda values: published.append(values) or True,
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    db = ObservationsDB(tmp_path / "observations.db")
    db.close()
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    archiver.main()

    assert published == [{"ArchiverSuccess": 1}]
    assert uploaded == []
    assert not (tmp_path / "archiver-heartbeat.json").exists()


def test_main_writes_and_uploads_baseline_after_prune(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-01", "2026-09-10"],
        "2026-09-10",
    )
    uploaded = []

    monkeypatch.setattr(archiver, "_archive_elapsed_dates", lambda *a, **k: True)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    archiver.main()

    baseline = json.loads((tmp_path / "all-baseline.json").read_text())
    assert baseline["min_service_date"] == "2026-08-01"
    assert baseline["max_service_date"] == "2026-08-01"
    assert baseline["routes"]["42"]["total_observations"] == 1
    assert baseline["stops"]["S1"]["total_observations"] == 1
    assert "state/all-baseline.json" in uploaded


def test_main_reuploads_baseline_after_resumed_prune(
    monkeypatch, tmp_path, capsys
):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-01", "2026-09-10"],
        "2026-09-10",
    )
    baseline_path = tmp_path / "all-baseline.json"
    baseline_path.write_text(
        json.dumps(
            {"min_service_date": "2026-08-01", "max_service_date": "2026-08-01"}
        )
    )
    uploaded = []

    monkeypatch.setattr(archiver, "_archive_elapsed_dates", lambda *a, **k: True)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    monkeypatch.setattr(archiver, "prune_window", lambda *a, **k: ({}, False))
    monkeypatch.setattr(archiver, "refresh_daily_chronicle", lambda *a, **k: [])

    archiver.main()

    assert "state/all-baseline.json" in uploaded
    assert "baseline re-uploaded after resumed prune" in capsys.readouterr().out


def test_main_finalizes_and_uploads_rewritten_daily(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-09-09", "2026-09-10"],
        "2026-09-10",
    )
    uploaded = []

    monkeypatch.setattr(archiver, "_archive_elapsed_dates", lambda *a, **k: True)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )

    archiver.main()

    daily = json.loads((tmp_path / "daily" / "2026-09-09.json").read_text())
    assert daily["service_date"] == "2026-09-09"
    assert daily["routes"]["42"]["total_observations"] == 1
    assert daily["stops"]["S1"]["total_observations"] == 1
    assert daily["as_of_poll"] is not None
    assert "state/daily/2026-09-09.json" in uploaded


def test_main_skips_prune_when_archive_write_raises(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-08-01", "2026-09-10"],
        "2026-09-10",
    )

    monkeypatch.setattr(archiver.s3, "filesystem", lambda: None)

    def missing(*a, **k):
        raise FileNotFoundError("no such key")

    def boom(*a, **k):
        raise RuntimeError("write failed")

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", missing)
    monkeypatch.setattr(archiver.archive_io, "write_observations", boom)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    with pytest.raises(RuntimeError, match="write failed"):
        archiver.main()


def test_main_uses_store_date_when_state_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(archiver, "STATE_DIR", tmp_path)
    db = _db_with_days(tmp_path, ["2026-08-28", "2026-08-29"], name="observations.db")
    db.close()
    captured = {}

    def archive(db, current_service_date, **kwargs):
        captured["current_service_date"] = current_service_date
        return False

    monkeypatch.setattr(archiver, "_archive_elapsed_dates", archive)
    monkeypatch.setattr(archiver, "_backup_snapshots", lambda *a, **k: True)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    archiver.main()

    assert captured["current_service_date"] == "2026-08-29"


def test_snapshot_uploads_current_and_unarchived_dates(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-09-09", "2026-09-10"])
    uploaded = []
    deleted = []
    written = []

    _patch_s3(monkeypatch, tmp_path)

    def missing(*a, **k):
        raise FileNotFoundError("no archive yet")

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", missing)
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    monkeypatch.setattr(
        archiver.s3, "delete_object", lambda key, **meta: deleted.append(key)
    )

    stats = db.service_date_stats()
    assert archiver._backup_snapshots(db, "2026-09-10", stats=stats) is True

    assert uploaded == [
        "state/snapshot/2026-09-09.parquet",
        "state/snapshot/2026-09-10.parquet",
    ]
    assert deleted == []
    assert [as_of for _, _, as_of in written] == [max_poll for _, max_poll in stats]
    assert not (tmp_path / "snapshot").exists() or not list((tmp_path / "snapshot").glob("*.parquet"))


def test_snapshot_skips_and_deletes_final_archive(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-09-09", "2026-09-10"])
    stats = db.service_date_stats()
    archived_poll = stats[0][1]
    uploaded = []
    deleted = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io,
        "read_archive_meta",
        lambda *a, **k: (archived_poll, 1),
    )
    monkeypatch.setattr(
        archiver.archive_io,
        "write_observations",
        _staged_writer(tmp_path, []),
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    monkeypatch.setattr(
        archiver.s3, "delete_object", lambda key, **meta: deleted.append(key)
    )

    assert archiver._backup_snapshots(db, "2026-09-10", stats=stats) is True

    assert uploaded == ["state/snapshot/2026-09-10.parquet"]
    assert deleted == ["state/snapshot/2026-09-09.parquet"]


def test_snapshot_skips_elapsed_date_when_snapshot_exists_and_keeps_it(
    monkeypatch, tmp_path
):
    db = _db_with_days(tmp_path, ["2026-09-09", "2026-09-10"])
    stats = db.service_date_stats()
    uploaded = []
    deleted = []

    _patch_s3(monkeypatch, tmp_path)

    def meta(path, filesystem=None):
        if path.endswith("archive/observations/2026-09-09.parquet"):
            raise FileNotFoundError(path)
        if path.endswith("state/snapshot/2026-09-09.parquet"):
            return 1, 1
        raise AssertionError(path)

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", meta)
    monkeypatch.setattr(
        archiver.archive_io,
        "write_observations",
        _staged_writer(tmp_path, []),
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    monkeypatch.setattr(
        archiver.s3, "delete_object", lambda key, **meta: deleted.append(key)
    )

    assert archiver._backup_snapshots(db, "2026-09-10", stats=stats) is True

    assert uploaded == ["state/snapshot/2026-09-10.parquet"]
    assert deleted == []


def test_snapshot_skips_elapsed_date_with_existing_snapshot_despite_growth(
    monkeypatch, tmp_path
):
    db = _db_with_days(
        tmp_path,
        ["2026-09-09", "2026-09-10"],
    )
    db.upsert([_row("2026-09-09", day=9, trip_id=f"X{i}") for i in range(1000)])
    stats = db.service_date_stats()
    max_poll = stats[0][1]
    uploaded = []
    deleted = []

    _patch_s3(monkeypatch, tmp_path)

    def meta(path, filesystem=None):
        if path.endswith("archive/observations/2026-09-09.parquet"):
            raise FileNotFoundError(path)
        if path.endswith("state/snapshot/2026-09-09.parquet"):
            return max_poll - 1, 1
        raise AssertionError(path)

    monkeypatch.setattr(archiver.archive_io, "read_archive_meta", meta)
    monkeypatch.setattr(
        archiver.archive_io,
        "write_observations",
        _staged_writer(tmp_path, []),
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True
    )
    monkeypatch.setattr(
        archiver.s3, "delete_object", lambda key, **meta: deleted.append(key)
    )

    assert archiver._backup_snapshots(db, "2026-09-10", stats=stats) is True

    assert uploaded == ["state/snapshot/2026-09-10.parquet"]
    assert deleted == []


def test_snapshot_delete_failure_warns_but_does_not_fail(
    monkeypatch, tmp_path, capsys
):
    db = _db_with_days(tmp_path, ["2026-09-09", "2026-09-10"])
    stats = db.service_date_stats()

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io,
        "read_archive_meta",
        lambda *a, **k: (stats[0][1], 1),
    )
    monkeypatch.setattr(
        archiver.archive_io,
        "write_observations",
        _staged_writer(tmp_path, []),
    )
    monkeypatch.setattr(archiver.s3, "upload", lambda key, path, **meta: True)

    def boom(*a, **k):
        raise RuntimeError("denied")

    monkeypatch.setattr(archiver.s3, "delete_object", boom)

    assert archiver._backup_snapshots(db, "2026-09-10", stats=stats) is True
    assert "delete failed" in capsys.readouterr().out


def test_snapshot_upload_failure_keeps_local(monkeypatch, tmp_path):
    db = _db_with_days(tmp_path, ["2026-09-10"])
    written = []

    _patch_s3(monkeypatch, tmp_path)
    monkeypatch.setattr(
        archiver.archive_io, "write_observations", _staged_writer(tmp_path, written)
    )
    monkeypatch.setattr(
        archiver.s3, "upload", lambda key, path, **meta: False
    )
    monkeypatch.setattr(archiver.s3, "delete_object", lambda key, **meta: None)

    assert archiver._backup_snapshots(
        db, "2026-09-10", stats=db.service_date_stats()
    ) is False
    assert (tmp_path / "staged.parquet").exists()


def test_main_snapshots_even_when_archive_fails(monkeypatch, tmp_path):
    _main_setup(
        monkeypatch,
        tmp_path,
        ["2026-09-09", "2026-09-10"],
        "2026-09-10",
    )
    events = []

    def archive(*a, **k):
        events.append("archive")
        return False

    def snapshot(*a, **k):
        events.append("snapshot")
        return True

    monkeypatch.setattr(archiver, "_archive_elapsed_dates", archive)
    monkeypatch.setattr(archiver, "_backup_snapshots", snapshot)
    monkeypatch.setattr(
        archiver, "prune_window", lambda *a, **k: pytest.fail("prune must not run")
    )

    archiver.main()

    assert events == ["archive", "snapshot"]


def test_record_success_publishes_metric(monkeypatch):
    published = []
    monkeypatch.setattr(
        archiver.metrics,
        "put_metrics",
        lambda values: published.append(values) or True,
    )

    archiver._record_success()

    assert published == [{"ArchiverSuccess": 1}]
