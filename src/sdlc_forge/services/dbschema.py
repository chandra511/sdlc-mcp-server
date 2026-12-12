"""Live database schemas: drift between environments (db_schema_diff) and index suggestions
(db_index_advisor).

Schemas are read with catalogue queries (information_schema and pg_indexes on PostgreSQL, sqlite_master and
the pragma table functions on SQLite). An environment with a database URL (dev, or config.database_url) is
read through the backend's db_query script; a deployed one through psql inside its database container or pod
(Provider.sql). Every statement runs read-only.
"""

from __future__ import annotations

import json
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import DataEntity, Project
from sdlc_forge.services import backend as be
from sdlc_forge.services import dbtools, providers
from sdlc_forge.services import environments as envs

Rows = list[list[str]]

SQL: dict[str, dict[str, str]] = {
    "postgresql": {
        "columns": (
            "select table_name, column_name, data_type, is_nullable from information_schema.columns "
            "where table_schema = current_schema() order by table_name, ordinal_position"
        ),
        "indexes": (
            "select tablename, indexname, indexdef from pg_indexes where schemaname = current_schema() "
            "order by tablename, indexname"
        ),
        "stats": (
            "select relname, seq_scan, coalesce(idx_scan, 0), n_live_tup from pg_stat_user_tables "
            "order by relname"
        ),
    },
    "sqlite": {
        "columns": (
            "select m.name, p.name, lower(p.type), "
            "case when p.\"notnull\" = 1 or p.pk > 0 then 'NO' else 'YES' end "
            "from sqlite_master m join pragma_table_info(m.name) p "
            "where m.type = 'table' and m.name not like 'sqlite_%' order by m.name, p.cid"
        ),
        "indexes": (
            "select m.name, il.name, group_concat(ii.name, ', ') from sqlite_master m "
            "join pragma_index_list(m.name) il join pragma_index_info(il.name) ii "
            "where m.type = 'table' and m.name not like 'sqlite_%' group by m.name, il.name "
            "union all select m.name, 'primary key', p.name from sqlite_master m "
            "join pragma_table_info(m.name) p "
            "where m.type = 'table' and m.name not like 'sqlite_%' and p.pk = 1 "
            "order by 1, 2"
        ),
    },
}
# Tables every backend pack creates for its own bookkeeping: not part of the application's schema.
BOOKKEEPING = {"alembic_version", "django_migrations", "knex_migrations", "knex_migrations_lock"}


def dialect_of(url: str) -> str:
    if url.startswith("sqlite"):
        return "sqlite"
    if url.startswith(("postgres", "postgresql")):
        return "postgresql"
    raise SDLCError(f"unsupported database URL scheme: {url.split(':', 1)[0]}")


async def fetch(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env_name: str, sql: str
) -> tuple[str, Rows]:
    """(dialect, rows as text) of one read-only statement in an environment's database."""
    try:
        url = dbtools.database_url(s, workspace, project, env_name)
    except SDLCError:
        url = None
    if url is None:
        env = envs.get_env(s, project, env_name)
        provider = providers.get(s, vault, workspace, runner, project, env)
        return "postgresql", await provider.sql(sql)
    res = await be.run_script(
        workspace, runner, project, "db_query", be.pack(project).query_script, url, sql, "50000", timeout=120
    )
    if not res.ok:
        raise SDLCError(
            f"reading the {env_name} database failed: {(res.stderr or res.stdout).strip()[-400:]}"
        )
    try:
        data = json.loads(res.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise SDLCError(f"unexpected output reading the {env_name} database") from exc
    return dialect_of(url), [["" if v is None else str(v) for v in row] for row in data["rows"]]


def _index_columns(indexdef: str) -> list[str]:
    """Columns of a PostgreSQL index definition (CREATE [UNIQUE] INDEX n ON t USING btree (a, b))."""
    m = re.search(r"\((.+)\)\s*(?:WHERE .*)?$", indexdef)
    return [c.strip().strip('"').split()[0] for c in m.group(1).split(",")] if m else []


async def snapshot(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env_name: str
) -> dict[str, Any]:
    """{"dialect", "tables": {table: {column: {"type", "nullable"}}},
    "indexes": {table: [{"name", "columns"}]}}"""
    dialect, _ = await fetch(s, vault, workspace, runner, project, env_name, "select 1")
    _, cols = await fetch(s, vault, workspace, runner, project, env_name, SQL[dialect]["columns"])
    _, idx = await fetch(s, vault, workspace, runner, project, env_name, SQL[dialect]["indexes"])
    tables: dict[str, dict[str, dict[str, Any]]] = {}
    for table, column, type_, nullable in (r[:4] for r in cols):
        if table not in BOOKKEEPING:
            tables.setdefault(table, {})[column] = {"type": type_.lower(), "nullable": nullable == "YES"}
    indexes: dict[str, list[dict[str, Any]]] = {}
    for table, name, definition in (r[:3] for r in idx):
        if table in tables:
            columns = (
                _index_columns(definition)
                if dialect == "postgresql"
                else [c.strip() for c in definition.split(",") if c.strip()]
            )
            indexes.setdefault(table, []).append({"name": name, "columns": columns})
    return {"env": env_name, "dialect": dialect, "tables": tables, "indexes": indexes}


def _same_type(a: str, b: str) -> bool:
    """Types match across dialects where they mean the same thing (dev on SQLite, staging on PostgreSQL)."""
    groups = (
        {"integer", "int", "int4", "bigint", "int8", "smallint"},
        {"varchar", "character varying", "text", "char", "character"},
        {"boolean", "bool"},
        {"datetime", "timestamp", "timestamp without time zone", "timestamp with time zone"},
        {"numeric", "decimal"},
        {"float", "real", "double precision", "float8"},
        {"uuid", "char(32)", "varchar(36)"},
        {"json", "jsonb"},
    )
    a, b = re.sub(r"\(.*\)$", "", a).strip(), re.sub(r"\(.*\)$", "", b).strip()
    return a == b or any(a in g and b in g for g in groups)


def diff(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    """Differences between two snapshots, from a's point of view."""
    ta, tb = a["tables"], b["tables"]
    out: dict[str, Any] = {
        "tables_only_in_" + a["env"]: sorted(set(ta) - set(tb)),
        "tables_only_in_" + b["env"]: sorted(set(tb) - set(ta)),
        "columns": [],
        "indexes": [],
    }
    loose = a["dialect"] != b["dialect"]
    for table in sorted(set(ta) & set(tb)):
        ca, cb = ta[table], tb[table]
        for col in sorted(set(ca) | set(cb)):
            if col not in cb:
                out["columns"].append({"table": table, "column": col, "only_in": a["env"]})
            elif col not in ca:
                out["columns"].append({"table": table, "column": col, "only_in": b["env"]})
            else:
                same = (
                    _same_type(ca[col]["type"], cb[col]["type"])
                    if loose
                    else ca[col]["type"] == cb[col]["type"]
                )
                if not same or ca[col]["nullable"] != cb[col]["nullable"]:
                    out["columns"].append(
                        {"table": table, "column": col, a["env"]: ca[col], b["env"]: cb[col]}
                    )
        ia = {tuple(i["columns"]) for i in a["indexes"].get(table, [])}
        ib = {tuple(i["columns"]) for i in b["indexes"].get(table, [])}
        out["indexes"] += [{"table": table, "columns": list(c), "only_in": a["env"]} for c in sorted(ia - ib)]
        out["indexes"] += [{"table": table, "columns": list(c), "only_in": b["env"]} for c in sorted(ib - ia)]
    out["in_sync"] = not any(out[k] for k in out)
    return out


async def schema_diff(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env_a: str, env_b: str
) -> dict[str, Any]:
    if env_a == env_b:
        raise SDLCError("compare two different environments")
    a = await snapshot(s, vault, workspace, runner, project, env_a)
    b = await snapshot(s, vault, workspace, runner, project, env_b)
    result = diff(a, b)
    result["dialects"] = {env_a: a["dialect"], env_b: b["dialect"]}
    if a["dialect"] != b["dialect"]:
        result["note"] = (
            f"{env_a} uses {a['dialect']} and {env_b} {b['dialect']}: equivalent types are treated as equal, "
            "and index names are ignored (only their columns are compared)."
        )
    if not result["in_sync"]:
        result["next_steps"] = [
            "db_migration_status on both environments: drift is usually a migration that ran on one only",
            "db_migrate the environment that is behind; hand-made changes belong in a migration "
            "(db_migration_create)",
        ]
    return result


# ---- index advisor --------------------------------------------------------------------------------------

_SELECT = re.compile(r"^\s*(select|with)\b", re.I)
_WRITE = re.compile(
    r"\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|attach|vacuum|analy[sz]e)\b", re.I
)
_PG_SEQ = re.compile(r"Seq Scan on (\w+)")
_PG_CAST = re.compile(r"::\"?[a-z_ ]+?\"?(\[\])?(?=[\s)=<>,]|$)", re.I)
_PG_FILTER = re.compile(r"\(*(?:\w+\.)?\"?(\w+)\"?\)*\s*(?:=|<>|<=|>=|<|>|~~\*?|IS\b)")


def pg_filter_column(line: str) -> str | None:
    """The first column a PostgreSQL plan's Filter compares: status in ((status)::text = 'open'::text)."""
    if "Filter:" not in line:
        return None
    m = _PG_FILTER.search(_PG_CAST.sub("", line.split("Filter:", 1)[1]))
    return m.group(1) if m else None


_SQLITE_SCAN = re.compile(r"^\s*(?:SCAN|SCAN TABLE)\s+(\w+)(?!.*\bUSING\b)", re.I)
_WHERE_COL = re.compile(r"\bwhere\b(.+?)(?:\border\b|\bgroup\b|\blimit\b|$)", re.I | re.S)


def _covered(table: str, column: str, snap: dict[str, Any]) -> bool:
    return any(i["columns"][:1] == [column] for i in snap["indexes"].get(table, []))


def _suggestion(table: str, columns: list[str], reason: str, entities: dict[str, str]) -> dict[str, Any]:
    name = f"ix_{table}_{'_'.join(columns)}"[:63]
    out: dict[str, Any] = {
        "table": table,
        "columns": columns,
        "reason": reason,
        "sql": f"CREATE INDEX {name} ON {table} ({', '.join(columns)});",
    }
    if table in entities:
        out["design"] = {"entity": entities[table], "index": {"columns": columns}}
    return out


async def index_advisor(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    queries: list[str],
) -> dict[str, Any]:
    snap = await snapshot(s, vault, workspace, runner, project, env_name)
    entities = {
        e.table_name: e.name for e in s.scalars(select(DataEntity).where(DataEntity.project_id == project.id))
    }
    suggestions: dict[tuple[str, tuple[str, ...]], dict[str, Any]] = {}

    def add(table: str, columns: list[str], reason: str) -> None:
        if table in snap["tables"] and not _covered(table, columns[0], snap):
            suggestions.setdefault((table, tuple(columns)), _suggestion(table, columns, reason, entities))

    # 1. Foreign keys without an index: every join and every "records of this parent" lookup scans the table.
    for table, columns in snap["tables"].items():
        for col in columns:
            if col.endswith("_id") and col != "id":
                add(table, [col], "foreign key column without an index (joins and lookups scan the table)")

    # 2. PostgreSQL statistics: large tables read mostly by sequential scans.
    hot: list[dict[str, Any]] = []
    if snap["dialect"] == "postgresql":
        _, stats = await fetch(s, vault, workspace, runner, project, env_name, SQL["postgresql"]["stats"])
        for table, seq, idx, rows in (r[:4] for r in stats):
            if int(rows or 0) >= 1000 and int(seq or 0) > int(idx or 0):
                hot.append(
                    {"table": table, "seq_scans": int(seq), "index_scans": int(idx), "rows": int(rows)}
                )

    # 3. The plans of queries the user gives (e.g. slow ones from the logs): which tables they scan.
    plans = []
    for q in queries:
        q = q.strip().rstrip(";")
        if not _SELECT.match(q) or _WRITE.search(q) or ";" in q:
            raise SDLCError(
                "queries must be single SELECT/WITH statements (only planned with EXPLAIN, never run)"
            )
        prefix = "EXPLAIN QUERY PLAN " if snap["dialect"] == "sqlite" else "EXPLAIN "
        _, plan_rows = await fetch(s, vault, workspace, runner, project, env_name, prefix + q)
        lines = [r[-1] for r in plan_rows]
        scanned: list[str] = []
        for line in lines:
            if snap["dialect"] == "postgresql":
                if m := _PG_SEQ.search(line):
                    scanned.append(m.group(1))
                if (col := pg_filter_column(line)) and scanned:
                    add(scanned[-1], [col], "sequential scan filtered on this column in: " + q[:120])
            elif m := _SQLITE_SCAN.match(line):
                scanned.append(m.group(1))
                where = _WHERE_COL.search(q)
                for col in re.findall(
                    r"(?:\w+\.)?(\w+)\s*(?:=|<|>|\bin\b|\blike\b)", where.group(1) if where else ""
                ):
                    if col in snap["tables"].get(m.group(1), {}):
                        add(m.group(1), [col], "full table scan filtered on this column in: " + q[:120])
        plans.append({"query": q[:300], "plan": lines[:40], "full_scans": sorted(set(scanned))})

    found = sorted(suggestions.values(), key=lambda x: (x["table"], x["columns"]))
    return {
        "env": env_name,
        "dialect": snap["dialect"],
        "suggestions": found,
        "sequential_scan_heavy_tables": hot,
        "plans": plans,
        "note": "Nothing was changed. Add an index to the design (data_model_define, the entity's indexes), "
        "then backend_generate and db_migration_create, so every environment gets it through a reviewed "
        "migration.",
    }
