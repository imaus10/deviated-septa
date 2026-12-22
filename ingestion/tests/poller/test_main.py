from datetime import date, datetime, timezone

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
