"""db_schema_diff and db_index_advisor.

The SQLite catalogue queries run against real SQLite databases (one per environment); the PostgreSQL path is
checked with psql/EXPLAIN output in the exact format the provider returns.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import dbschema, providers

from .test_phase3_backend import call, fails

DEV = """
create table users (id integer primary key, email varchar(255) not null);
create table orders (id integer primary key, user_id integer not null references users(id),
    product_id integer, status varchar(20), total numeric(12, 2));
create index ix_orders_user_id on orders (user_id);
create table alembic_version (version_num varchar(32) not null);
"""
STAGING = """
create table users (id integer primary key, email varchar(255) not null);
create table orders (id integer primary key, user_id integer not null references users(id),
    product_id integer, status text not null);
create table audit (id integer primary key, note text);
"""


def _db(path: Path, ddl: str) -> Path:
    con = sqlite3.connect(path)
    con.executescript(ddl)
    con.close()
    return path


@pytest.fixture
def sqlite_envs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    dbs = {"dev": _db(tmp_path / "dev.db", DEV), "staging": _db(tmp_path / "staging.db", STAGING)}

    async def fetch(s: Any, vault: Any, ws: Any, runner: Any, project: Any, env: str, sql: str) -> Any:
        if env not in dbs:
            raise AssertionError(f"unexpected env {env}")
        con = sqlite3.connect(f"file:{dbs[env]}?mode=ro", uri=True)  # read-only, like the real path
        try:
            rows = con.execute(sql).fetchall()
        finally:
            con.close()
        return "sqlite", [["" if v is None else str(v) for v in r] for r in rows]

    monkeypatch.setattr(dbschema, "fetch", fetch)
    return dbs


async def test_schema_diff_finds_drift(app: App, sqlite_envs: dict[str, Path]) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Drift", init_git=False))["slug"]
        out = await call(c, "db_schema_diff", project=slug, env_a="dev", env_b="staging")
        assert not out["in_sync"]
        assert out["tables_only_in_staging"] == ["audit"] and out["tables_only_in_dev"] == []
        cols = {(x["table"], x["column"]): x for x in out["columns"]}
        assert cols[("orders", "total")]["only_in"] == "dev"
        status = cols[("orders", "status")]  # varchar(20) NULL vs text NOT NULL
        assert status["dev"] == {"type": "varchar(20)", "nullable": True}
        assert status["staging"] == {"type": "text", "nullable": False}
        assert {"table": "orders", "columns": ["user_id"], "only_in": "dev"} in out["indexes"]
        assert "alembic_version" not in str(out)  # migration bookkeeping is not the app's schema
        assert out["next_steps"]
        assert "two different" in await fails(c, "db_schema_diff", project=slug, env_a="dev", env_b="dev")


async def test_index_advisor_on_sqlite(app: App, sqlite_envs: dict[str, Path]) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Idx", init_git=False))["slug"]
        await call(
            c,
            "data_model_define",
            project=slug,
            entities=[
                {"name": "Order", "table_name": "orders", "fields": [{"name": "status", "type": "string"}]}
            ],
        )
        out = await call(
            c,
            "db_index_advisor",
            project=slug,
            env="dev",
            queries=["select id from orders where status = 'open' order by id"],
        )
        found = {(x["table"], tuple(x["columns"])): x for x in out["suggestions"]}
        # product_id has no index; user_id has one; the primary key covers id
        assert ("orders", ("product_id",)) in found and ("orders", ("user_id",)) not in found
        assert (
            found[("orders", ("product_id",))]["sql"]
            == "CREATE INDEX ix_orders_product_id ON orders (product_id);"
        )
        assert found[("orders", ("status",))]["design"] == {
            "entity": "Order",
            "index": {"columns": ["status"]},
        }
        assert out["plans"][0]["full_scans"] == ["orders"]
        for bad in ("delete from orders", "select 1; select 2", "select * from orders where x = (analyze)"):
            assert "SELECT/WITH" in await fails(c, "db_index_advisor", project=slug, env="dev", queries=[bad])


def test_postgres_index_definitions_and_plans() -> None:
    assert dbschema._index_columns("CREATE UNIQUE INDEX users_pkey ON public.users USING btree (id)") == [
        "id"
    ]
    assert dbschema._index_columns(
        'CREATE INDEX ix ON public.orders USING btree ("user_id", created_at DESC) WHERE (deleted_at IS NULL)'
    ) == ["user_id", "created_at"]
    rows = providers.psql_rows("orders\tid\tinteger\tNO\norders\tnote\ttext\tYES\n\n")
    assert rows == [["orders", "id", "integer", "NO"], ["orders", "note", "text", "YES"]]
    line = "  ->  Seq Scan on orders  (cost=0.00..35.50 rows=10 width=4)"
    assert dbschema._PG_SEQ.search(line).group(1) == "orders"  # type: ignore[union-attr]
    flt = "        Filter: ((status)::text = 'open'::text)"
    assert dbschema.pg_filter_column(flt) == "status"
    assert dbschema.pg_filter_column("Filter: (o.user_id = 42)") == "user_id"
    assert dbschema.pg_filter_column("Filter: ((created_at)::date >= '2026-01-01'::date)") == "created_at"
    assert dbschema.pg_filter_column("Hash Cond: (a.id = b.a_id)") is None
    assert dbschema._same_type("integer", "int4") and dbschema._same_type("varchar(20)", "character varying")
    assert not dbschema._same_type("integer", "text")


async def test_postgres_snapshot_through_the_provider(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    psql = {
        "columns": "orders\tid\tinteger\tNO\norders\tuser_id\tinteger\tNO\n",
        "indexes": "orders\torders_pkey\tCREATE UNIQUE INDEX orders_pkey ON public.orders USING btree (id)\n",
        "stats": "orders\t900\t3\t50000\n",
    }
    seen: list[str] = []

    async def sql(self: providers.Provider, query: str) -> list[list[str]]:
        seen.append(query)
        key = next((k for k, v in dbschema.SQL["postgresql"].items() if v == query), None)
        return providers.psql_rows(psql[key]) if key else [["1"]]

    monkeypatch.setattr(providers.ComposeProvider, "sql", sql)
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Pg", init_git=False))["slug"]
        out = await call(c, "db_index_advisor", project=slug, env="staging")
    assert out["dialect"] == "postgresql"
    assert [x["columns"] for x in out["suggestions"]] == [["user_id"]]
    assert out["sequential_scan_heavy_tables"] == [
        {"table": "orders", "seq_scans": 900, "index_scans": 3, "rows": 50000}
    ]
    assert dbschema.SQL["postgresql"]["stats"] in seen


async def test_unsupported_provider_explains(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Cloud", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="cloud", provider="aws-ecs")
        msg = await fails(c, "db_schema_diff", project=slug, env_a="cloud", env_b="dev")
        assert "not available for the aws-ecs provider" in msg and "config.database_url" in msg
