"""Check that the Alembic migrations produce the schema the models expect."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy import create_engine, inspect
from sqlmodel import Session, SQLModel, select

from green_gov_rag.models import Chunk

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _upgrade_to_head(database_url: str) -> None:
    """Run migrations in a subprocess, because settings are loaded at import."""
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR,
        env={**os.environ, "DATABASE_URL": database_url},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_migrated_database_matches_models(tmp_path):
    """Every model column must exist after `alembic upgrade head`."""
    database_url = f"sqlite:///{tmp_path / 'migrated.db'}"
    _upgrade_to_head(database_url)

    engine = create_engine(database_url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    missing = {}
    for table in SQLModel.metadata.sorted_tables:
        expected = {column.name for column in table.columns}
        actual = (
            {column["name"] for column in inspector.get_columns(table.name)}
            if table.name in tables
            else set()
        )
        if expected - actual:
            missing[table.name] = sorted(expected - actual)

    assert missing == {}

    with Session(engine) as session:
        assert session.exec(select(Chunk)).all() == []
