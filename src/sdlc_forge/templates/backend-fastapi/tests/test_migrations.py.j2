"""The Alembic migrations must build exactly the schema the models describe."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine

from app.db.base import Base

ROOT = Path(__file__).resolve().parents[1]


def test_migrations_match_models(tmp_path: Path) -> None:
    if not any((ROOT / "migrations" / "versions").glob("*.py")):
        pytest.skip("no migrations yet (run db_migration_create)")
    url = f"sqlite:///{(tmp_path / 'migrations.db').as_posix()}"
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = create_engine(url)
    with engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": False}), Base.metadata)
    engine.dispose()
    assert diff == [], f"models changed without a migration: {diff}"
    command.downgrade(cfg, "base")
