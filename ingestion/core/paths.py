"""Canonical local data and state paths."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

INGESTION_DIR = Path(__file__).resolve().parents[1]
ENV_FILE = INGESTION_DIR.parent / ".env"

load_dotenv(ENV_FILE)


def _build_paths(env) -> tuple[Path, Path, Path, Path]:
    ingestion_dir = Path(__file__).resolve().parents[1]
    data_dir = Path(env.get("SEPTA_DATA_DIR") or ingestion_dir / "data")
    state_dir = Path(env.get("SEPTA_STATE_DIR") or ingestion_dir / "state")
    return ingestion_dir, data_dir, state_dir, state_dir / "static.db"


INGESTION_DIR, DATA_DIR, STATE_DIR, STATIC_DB = _build_paths(os.environ)
