"""The migrations in app/migrations must describe exactly the schema the models describe."""

from __future__ import annotations

from io import StringIO
from pathlib import Path

import pytest
from django.core.management import call_command

MIGRATIONS = Path(__file__).resolve().parents[1] / "app" / "migrations"


@pytest.mark.django_db
def test_migrations_match_models() -> None:
    if not any(p.name != "__init__.py" for p in MIGRATIONS.glob("*.py")):
        pytest.skip("no migrations yet (run db_migration_create)")
    out = StringIO()
    try:
        call_command("makemigrations", "app", "--check", "--dry-run", stdout=out, stderr=out)
    except SystemExit:
        pytest.fail(f"models changed without a migration:\n{out.getvalue()}")


# Outside a transaction: SQLite's schema editor refuses to run inside one.
@pytest.mark.django_db(transaction=True)
def test_migrations_have_sql() -> None:
    """Every migration renders to SQL for this database (catches broken operations early)."""
    files = sorted(p.stem for p in MIGRATIONS.glob("0*.py"))
    if not files:
        pytest.skip("no migrations yet (run db_migration_create)")
    for name in files:
        out = StringIO()
        call_command("sqlmigrate", "app", name, stdout=out)
        assert out.getvalue().strip(), name
