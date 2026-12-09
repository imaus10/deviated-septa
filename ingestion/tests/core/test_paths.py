from core.paths import _build_paths


def test_build_paths_defaults():
    ingestion_dir, data_dir, state_dir, static_db = _build_paths({})

    assert data_dir == ingestion_dir / "data"
    assert state_dir == ingestion_dir / "state"
    assert static_db == state_dir / "static.db"


def test_build_paths_env_overrides(tmp_path):
    data_dir = tmp_path / "custom-data"
    state_dir = tmp_path / "custom-state"

    _, built_data_dir, built_state_dir, static_db = _build_paths(
        {
            "SEPTA_DATA_DIR": str(data_dir),
            "SEPTA_STATE_DIR": str(state_dir),
        }
    )

    assert built_data_dir == data_dir
    assert built_state_dir == state_dir
    assert static_db == state_dir / "static.db"
