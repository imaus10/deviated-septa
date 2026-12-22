from datetime import date, datetime, timezone

from core.state import (
    DEFAULT_STATE,
    ObservationsDB,
    load_state,
    save_state,
)


class _FakeClock:
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def monotonic(self):
        self.t += 0.1
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)


def _row(
    trip_id="t1",
    stop_seq=1,
    service_date=date(2026, 8, 19),
    route_id="42",
    stop_id="A",
    delay=60,
    category="on_time",
    vehicle_id=None,
    poll_ts=None,
):
    return {
        "trip_id": trip_id,
        "stop_sequence": stop_seq,
        "service_date": service_date,
        "route_id": route_id,
        "stop_id": stop_id,
        "delay_seconds": delay,
        "category": category,
        "vehicle_id": vehicle_id,
        "predicted_time": datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc),
        "poll_timestamp": poll_ts or datetime(2026, 8, 19, 21, 1, tzinfo=timezone.utc),
    }


class TestSchema:
    def test_creates_table(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            row = db.conn.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type='table' AND name='observations'"
            ).fetchone()
            assert row[0] == "observations"
        finally:
            db.close()

    def test_without_rowid(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            sql = db.conn.execute(
                "SELECT sql FROM sqlite_master WHERE name='observations'"
            ).fetchone()[0]
            assert "WITHOUT ROWID" in sql
        finally:
            db.close()


class TestUpsert:
    def test_inserts_new_rows(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert([_row()])
            db.upsert([_row(trip_id="t2")])
            assert db.count() == 2
        finally:
            db.close()

    def test_overwrite_same_pk(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert([_row(delay=60)])
            db.upsert([_row(delay=400, category="late")])
            assert db.count() == 1
            rows = db.export_day("2026-08-19")
            assert len(rows) == 1
            assert rows[0][5] == 400  # delay_seconds
            assert rows[0][6] == "late"  # category
        finally:
            db.close()

    def test_empty_batch(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert([])
            assert db.count() == 0
        finally:
            db.close()


class TestRollup:
    def test_route_rollup(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="t1", route_id="42", stop_id="A", delay=60),
                    _row(trip_id="t2", route_id="42", stop_id="B", delay=-120, category="early"),
                    _row(trip_id="t3", route_id="55", stop_id="C", delay=400, category="late"),
                ]
            )
            routes = db.rollup_routes("2026-08-19")
            assert routes["42"]["total_observations"] == 2
            assert routes["42"]["on_time_count"] == 1
            assert routes["42"]["early_count"] == 1
            assert routes["42"]["late_count"] == 0
            assert routes["42"]["delay_sum"] == -60
            assert routes["55"]["total_observations"] == 1
            assert routes["55"]["late_count"] == 1
        finally:
            db.close()

    def test_stop_rollup(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="t1", route_id="42", stop_id="A", delay=60),
                    _row(trip_id="t2", route_id="42", stop_id="A", delay=400, category="late"),
                ]
            )
            stops = db.rollup_stops("2026-08-19")
            assert stops["A"]["total_observations"] == 2
            assert stops["A"]["on_time_count"] == 1
            assert stops["A"]["late_count"] == 1
            assert stops["A"]["delay_sum"] == 460
        finally:
            db.close()

    def test_filters_by_service_date(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="t1", service_date=date(2026, 8, 18)),
                    _row(trip_id="t2", service_date=date(2026, 8, 19)),
                ]
            )
            routes = db.rollup_routes("2026-08-19")
            assert routes["42"]["total_observations"] == 1
        finally:
            db.close()


class TestHourlyRollup:
    def test_routes_since_filters_poll_timestamp(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            recent = datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc)
            old = datetime(2026, 8, 19, 20, 0, tzinfo=timezone.utc)
            db.upsert(
                [
                    _row(trip_id="t1", poll_ts=recent),
                    _row(trip_id="t2", poll_ts=old),
                    _row(trip_id="t3", service_date=date(2026, 8, 18), poll_ts=recent),
                ]
            )
            since = int(recent.timestamp()) - 1
            routes = db.rollup_routes_since(since)
            stops = db.rollup_stops_since(since)
            assert routes["42"]["total_observations"] == 2
            assert routes["42"]["on_time_count"] == 2
            assert stops["A"]["total_observations"] == 2
        finally:
            db.close()

    def test_since_ignores_service_date(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            recent = datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc)
            db.upsert(
                [
                    _row(trip_id="t1", service_date=date(2026, 8, 20), poll_ts=recent),
                    _row(trip_id="t2", service_date=date(2026, 8, 19), poll_ts=recent),
                ]
            )
            since = int(recent.timestamp()) - 1
            assert db.rollup_routes_since(since)["42"]["total_observations"] == 2
            assert db.rollup_routes_since(int(recent.timestamp()) + 1) == {}
        finally:
            db.close()


class TestWindowRollups:
    def test_for_dates_filters_by_service_date(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="t1", service_date=date(2026, 8, 19)),
                    _row(trip_id="t2", service_date=date(2026, 8, 20)),
                    _row(trip_id="t3", service_date=date(2026, 8, 21)),
                ]
            )
            routes = db.rollup_routes_for_dates([date(2026, 8, 20), "2026-08-21"])
            stops = db.rollup_stops_for_dates(["2026-08-20"])
            assert routes["42"]["total_observations"] == 2
            assert stops["A"]["total_observations"] == 1
        finally:
            db.close()

    def test_empty_dates(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            assert db.rollup_routes_for_dates([]) == {}
            assert db.rollup_stops_for_dates([]) == {}
        finally:
            db.close()


class TestServiceDateStats:
    def test_sorted_dates_with_max_poll(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            t_a = datetime(2026, 8, 20, 1, 0, tzinfo=timezone.utc)
            t_b = datetime(2026, 8, 19, 21, 0, tzinfo=timezone.utc)
            db.upsert(
                [
                    _row(trip_id="t1", service_date=date(2026, 8, 20), poll_ts=t_a),
                    _row(trip_id="t2", service_date=date(2026, 8, 19), poll_ts=t_b),
                ]
            )
            assert db.service_date_stats() == [
                ("2026-08-19", int(t_b.timestamp())),
                ("2026-08-20", int(t_a.timestamp())),
            ]
        finally:
            db.close()


class TestLifecycle:
    def test_drain_service_date_isolates_dates(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="t1", service_date=date(2026, 8, 18)),
                    _row(trip_id="t2", service_date=date(2026, 8, 19)),
                ]
            )
            db.drain_service_date("2026-08-18")
            assert db.count() == 1
            assert db.count("2026-08-19") == 1
            assert db.count("2026-08-18") == 0
        finally:
            db.close()

    def test_delete_service_date_batch_deletes_exact_rows(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id="a", stop_seq=1, service_date=date(2026, 8, 18)),
                    _row(trip_id="a", stop_seq=2, service_date=date(2026, 8, 18)),
                    _row(trip_id="a", stop_seq=3, service_date=date(2026, 8, 18)),
                    _row(trip_id="b", stop_seq=1, service_date=date(2026, 8, 18)),
                    _row(trip_id="b", stop_seq=2, service_date=date(2026, 8, 18)),
                    _row(trip_id="keep", service_date=date(2026, 8, 19)),
                ]
            )
            # Trip-granular deletion would remove all three "a" rows here.
            assert db.delete_service_date_batch("2026-08-18", 2) == 2
            assert db.count("2026-08-18") == 3
            assert db.count("2026-08-19") == 1
            assert len(db.export_day("2026-08-18")) == 3
        finally:
            db.close()

    def test_delete_service_date_batch_queries_use_seeks_not_scans(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            select_plan = db.conn.execute(
                "EXPLAIN QUERY PLAN SELECT trip_id, stop_sequence FROM observations "
                "WHERE service_date = ? LIMIT ?",
                ("2026-08-18", 2),
            ).fetchall()
            delete_plan = db.conn.execute(
                "EXPLAIN QUERY PLAN DELETE FROM observations "
                "WHERE trip_id = ? AND stop_sequence = ? AND service_date = ?",
                ("a", 1, "2026-08-18"),
            ).fetchall()
            assert all("SCAN observations" not in row[3] for row in select_plan)
            assert all("SCAN observations" not in row[3] for row in delete_plan)
        finally:
            db.close()

    def test_drain_service_date_deletes_all_in_batches(self, tmp_path, monkeypatch):
        clock = _FakeClock()
        monkeypatch.setattr("core.state.time", clock)
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id=f"t{i}", service_date=date(2026, 8, 18))
                    for i in range(25)
                ]
                + [_row(trip_id="keep", service_date=date(2026, 8, 19))]
            )
            assert db.drain_service_date(
                "2026-08-18", batch_size=10, txn_seconds=0.1, pause_seconds=0.05
            ) == 25
            assert db.count("2026-08-18") == 0
            assert db.count("2026-08-19") == 1
            assert clock.sleeps == [0.05, 0.05, 0.05]
        finally:
            db.close()

    def test_drain_service_date_adapts_batch_toward_target(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("core.state.time", _FakeClock())
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert(
                [
                    _row(trip_id=f"t{i}", service_date=date(2026, 8, 18))
                    for i in range(25)
                ]
            )
            limits = []
            real = db.delete_service_date_batch

            def record(service_date, limit):
                limits.append(limit)
                return real(service_date, limit)

            db.delete_service_date_batch = record
            assert db.drain_service_date(
                "2026-08-18",
                batch_size=5,
                txn_seconds=1.0,
            ) == 25
            assert db.count("2026-08-18") == 0
            assert limits[:3] == [5, 10, 20]
        finally:
            db.close()

    def test_export_day(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert([_row(trip_id="t1"), _row(trip_id="t2", service_date=date(2026, 8, 18))])
            rows = db.export_day("2026-08-19")
            assert len(rows) == 1
            assert rows[0][0] == "t1"  # trip_id
        finally:
            db.close()

    def test_iter_day_streams_rows(self, tmp_path):
        db = ObservationsDB(tmp_path / "obs.db")
        try:
            db.upsert([_row(trip_id="t1"), _row(trip_id="t2", service_date=date(2026, 8, 18))])
            rows = list(db.iter_day("2026-08-19"))
            assert len(rows) == 1
            assert rows[0][0] == "t1"
        finally:
            db.close()


class TestState:
    def test_defaults_when_missing(self, tmp_path):
        assert load_state(str(tmp_path / "state")) == DEFAULT_STATE

    def test_round_trip(self, tmp_path):
        d = tmp_path / "state"
        save_state(str(d), "2026-08-19", 1783374000.0)
        state = load_state(str(d))
        assert state["service_date"] == "2026-08-19"
        assert state["last_poll_ts"] == 1783374000

    def test_accepts_date_object(self, tmp_path):
        d = tmp_path / "state"
        save_state(str(d), date(2026, 8, 19), 1783374000.0)
        assert load_state(str(d))["service_date"] == "2026-08-19"