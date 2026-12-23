import json
import time
from datetime import date, datetime, timezone

import pytest

import poller.main as main
from core.state import ObservationsDB


def _row(service_date, day=1):
    return {
        "trip_id": "T1",
        "stop_sequence": 1,
        "service_date": service_date,
        "route_id": "42",
        "stop_id": "S1",
        "delay_seconds": 10,
        "category": "on_time",
        "vehicle_id": None,
        "predicted_time": datetime(2026, 8, day, 8, 0, tzinfo=timezone.utc),
        "poll_timestamp": datetime(2026, 8, day, 8, 0, tzinfo=timezone.utc),
    }


def test_drain_service_date_batches(tmp_path):
    db = ObservationsDB(tmp_path / "obs.db")
    rows = [{**_row("2026-08-28"), "trip_id": f"T{i}"} for i in range(25)]
    rows.append(_row("2026-08-29"))
    db.upsert(rows)

    n = db.drain_service_date("2026-08-28", batch_size=10, txn_seconds=0.1)

    assert n == 25
    assert db.count("2026-08-28") == 0
    assert db.count("2026-08-29") == 1  # other dates untouched


def test_resolve_current_service_date_skips_store_query_when_present():
    class NoStoreQuery:
        def store_dates(self):
            raise AssertionError("store_dates should not be queried")

    present = {date(2026, 8, 19), date(2026, 8, 20)}
    assert main._resolve_current_service_date(present, NoStoreQuery()) == "2026-08-20"


def test_resolve_current_service_date_falls_back_to_store():
    class FakeDB:
        def store_dates(self):
            return ["2026-08-18", "2026-08-19"]

    assert main._resolve_current_service_date(set(), FakeDB()) == "2026-08-19"


def test_resolve_current_service_date_falls_back_to_eastern_today(monkeypatch):
    monkeypatch.setattr(main, "_eastern_today", lambda: "2026-08-21")

    class EmptyDB:
        def store_dates(self):
            return []

    assert main._resolve_current_service_date(set(), EmptyDB()) == "2026-08-21"


class _FakeStatic:
    def iter_trips(self):
        return iter([("t1", "42"), ("t2", "42"), ("t3", "10")])


class _FakeDB:
    def last_service_date_for_routes(self, route_ids):
        return {"62": "2026-08-10"}


def test_refresh_static_derived_closes_dropped_route(monkeypatch, tmp_path):
    metadata = {
        "routes": {
            "42": {"route_name": "42", "route_type": 3},
            "10": {"route_name": "10", "route_type": 0},
            "62": {"route_name": "62", "route_type": 3},
        },
        "stops": {"A": {"stop_name": "A", "stop_lat": 39.95, "stop_lon": -75.16}},
        "calendar": {"wk": {"start_date": "20260823", "end_date": "20260920"}},
    }
    uploaded = []
    captured = {}

    monkeypatch.setattr(main, "STATE_DIR", tmp_path)
    monkeypatch.setattr(
        main.route_geometries,
        "build_geometries",
        lambda static, meta: [{"route_id": "42"}],
    )
    monkeypatch.setattr(main.s3, "object_exists", lambda key: False)  # no existing ledger yet
    monkeypatch.setattr(main.s3, "upload", lambda key, path, **meta: uploaded.append(key) or True)
    monkeypatch.setattr(
        main.archive_io,
        "write_routes_registry",
        lambda routes, d: captured.setdefault("routes", routes) or tmp_path / "routes.parquet",
    )
    monkeypatch.setattr(
        main.archive_io,
        "write_stops_registry",
        lambda stops, d: captured.setdefault("stops", stops) or tmp_path / "stops.parquet",
    )

    main._refresh_static_derived(metadata, _FakeStatic(), _FakeDB())

    assert captured["routes"]["42"]["valid_to"] is None       # active, open-ended
    assert captured["routes"]["10"]["valid_to"] is None
    assert captured["routes"]["62"]["valid_to"] == "2026-08-10"  # dropped, closed
    assert captured["routes"]["62"]["valid_from"] == "2026-08-23"  # calendar fallback
    assert "public/geometries.json" in uploaded
    assert "archive/routes.parquet" in uploaded
    assert "archive/stops.parquet" in uploaded


class _TripDescriptor:
    def __init__(self, trip_id):
        self.trip_id = trip_id
        self.schedule_relationship = 0


class _TripUpdate:
    def __init__(self, trip_id):
        self.trip = _TripDescriptor(trip_id)


class _Entity:
    def __init__(self, trip_id):
        self.trip_update = _TripUpdate(trip_id)

    def HasField(self, name):
        return name == "trip_update"


class _Header:
    def __init__(self, timestamp):
        self.timestamp = timestamp


class _Feed:
    def __init__(self, trip_ids, timestamp):
        self.entity = [_Entity(trip_id) for trip_id in trip_ids]
        self.header = _Header(timestamp)


class _CycleStatic:
    def __init__(self, routes):
        self._routes = routes

    def route_for_trip(self, trip_id):
        return self._routes.get(trip_id)

    def close(self):
        pass


def _cycle_setup(
    monkeypatch,
    tmp_path,
    *,
    feed_timestamp=None,
    upload_ok=True,
    feed_unavailable=False,
    extract_error=False,
):
    state_dir = tmp_path / "state"
    monkeypatch.setattr(main, "STATE_DIR", state_dir)
    monkeypatch.setattr(main, "STATIC_DB", tmp_path / "static.db")
    monkeypatch.setattr(main, "DATA_DIR", tmp_path / "data")

    static = _CycleStatic({"T1": "42", "T2": None})
    monkeypatch.setattr(
        main.gtfs_static, "check_and_update", lambda *a: (static, False)
    )
    monkeypatch.setattr(main.gtfs_static, "load_local_metadata", lambda *a: {})

    timestamp = (
        int(time.time()) - 120 if feed_timestamp is None else feed_timestamp
    )
    feed = _Feed(["T1", "T2"], timestamp)

    if feed_unavailable:
        def fetch(*a):
            raise main.gtfs_rt.FeedUnavailable("feed down")
    else:
        def fetch(*a):
            return feed

    monkeypatch.setattr(main.gtfs_rt, "fetch_trip_updates", fetch)

    observations = [
        {
            "trip_id": "T1",
            "stop_sequence": 1,
            "service_date": date(2026, 8, 1),
            "stop_id": "S1",
            "delay_seconds": 10,
            "vehicle_id": None,
            "predicted_time": datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc),
            "poll_timestamp": datetime(2026, 8, 1, 8, 0, tzinfo=timezone.utc),
        }
    ]

    if extract_error:
        def extract(*a):
            raise RuntimeError("boom")
    else:
        def extract(*a):
            return observations

    monkeypatch.setattr(main.gtfs_rt, "extract_observations", extract)
    monkeypatch.setattr(main, "build_current", lambda *a, **k: {"periods": {}})

    uploads = []

    def upload(key, path, **meta):
        uploads.append(key)
        return upload_ok if key == "public/current.json" else True

    monkeypatch.setattr(main.s3, "upload", upload)
    published = []
    monkeypatch.setattr(
        main.metrics,
        "put_metrics",
        lambda values: published.append(values) or True,
    )
    return published, uploads


def test_main_success_writes_heartbeat_and_publishes_metrics(
    monkeypatch, tmp_path
):
    published, uploads = _cycle_setup(monkeypatch, tmp_path)

    main.main()

    heartbeat = json.loads((tmp_path / "state" / "heartbeat.json").read_text())
    assert heartbeat["status"] == "ok"
    assert heartbeat["service_date"] == "2026-08-01"
    assert heartbeat["rows"] == 1
    assert heartbeat["active_trips"] == 2
    assert heartbeat["in_scope_trips"] == 1
    assert heartbeat["matched_trips"] == 1
    assert heartbeat["feed_age_seconds"] >= 100
    assert heartbeat["duration_seconds"] >= 0

    assert "public/current.json" in uploads
    assert "state/heartbeat.json" in uploads
    assert len(published) == 1
    assert published[0]["PollerSuccess"] == 1
    assert published[0]["CycleDurationSeconds"] >= 0
    assert published[0]["FeedAgeSeconds"] >= 100


def test_main_upload_failure_omits_success_metric(monkeypatch, tmp_path):
    published, uploads = _cycle_setup(monkeypatch, tmp_path, upload_ok=False)

    main.main()

    heartbeat = json.loads((tmp_path / "state" / "heartbeat.json").read_text())
    assert heartbeat["status"] == "upload_failed"
    assert published == []
    assert "public/current.json" in uploads
    assert "state/heartbeat.json" in uploads


def test_main_feed_unavailable_skips_without_success_metric(
    monkeypatch, tmp_path
):
    published, uploads = _cycle_setup(
        monkeypatch, tmp_path, feed_unavailable=True
    )

    main.main()

    heartbeat = json.loads((tmp_path / "state" / "heartbeat.json").read_text())
    assert heartbeat["status"] == "feed_unavailable"
    assert heartbeat["rows"] == 0
    assert published == []
    assert "public/current.json" not in uploads
    assert "state/heartbeat.json" in uploads


def test_main_exception_propagates_without_heartbeat(monkeypatch, tmp_path):
    published, uploads = _cycle_setup(monkeypatch, tmp_path, extract_error=True)

    with pytest.raises(RuntimeError, match="boom"):
        main.main()

    assert not (tmp_path / "state" / "heartbeat.json").exists()
    assert published == []
    assert uploads == []


def test_main_skips_feed_age_metric_when_header_timestamp_missing(
    monkeypatch, tmp_path
):
    published, _uploads = _cycle_setup(
        monkeypatch, tmp_path, feed_timestamp=0
    )

    main.main()

    heartbeat = json.loads((tmp_path / "state" / "heartbeat.json").read_text())
    assert heartbeat["status"] == "ok"
    assert heartbeat["feed_age_seconds"] is None
    assert "FeedAgeSeconds" not in published[0]
    assert published[0]["PollerSuccess"] == 1
