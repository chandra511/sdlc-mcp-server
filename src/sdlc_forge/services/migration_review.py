"""Static safety review of Alembic migration scripts (no database needed).

Flags operations that lose data, fail on non-empty tables, lock or break a running app during deploy."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

_OP_TARGETS = {"op", "batch_op"}


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _const(node: ast.expr | None) -> Any:
    return node.value if isinstance(node, ast.Constant) else None


def _arg(call: ast.Call, i: int) -> Any:
    return _const(call.args[i]) if len(call.args) > i else None


def _func(node: ast.FunctionDef | None) -> list[ast.Call]:
    if node is None:
        return []
    return [
        n
        for n in ast.walk(node)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and isinstance(n.func.value, ast.Name)
        and n.func.value.id in _OP_TARGETS
    ]


def _batch_tables(fn: ast.FunctionDef | None) -> dict[int, str]:
    """Line ranges of `with op.batch_alter_table("t") as batch_op:` blocks -> table name."""
    out: dict[int, str] = {}
    if fn is None:
        return out
    for node in ast.walk(fn):
        if isinstance(node, ast.With):
            for item in node.items:
                c = item.context_expr
                if (
                    isinstance(c, ast.Call)
                    and isinstance(c.func, ast.Attribute)
                    and c.func.attr == "batch_alter_table"
                ):
                    table = _arg(c, 0)
                    for inner in ast.walk(node):
                        if hasattr(inner, "lineno"):
                            out[inner.lineno] = str(table)
    return out


def _column_call(node: ast.expr | None) -> ast.Call | None:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "Column":
        return node
    return None


def review_source(source: str, filename: str = "<migration>") -> dict[str, Any]:
    tree = ast.parse(source, filename)
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    up, down = funcs.get("upgrade"), funcs.get("downgrade")
    revision = next(
        (
            _const(n.value)
            for n in tree.body
            if isinstance(n, ast.Assign | ast.AnnAssign)
            and any(
                isinstance(t, ast.Name) and t.id == "revision"
                for t in ([n.target] if isinstance(n, ast.AnnAssign) else n.targets)
            )
        ),
        None,
    )
    tables = _batch_tables(up)
    findings: list[dict[str, Any]] = []

    def add(sev: str, rule: str, call: ast.Call, msg: str, fix: str) -> None:
        findings.append({"severity": sev, "rule": rule, "line": call.lineno, "message": msg, "fix": fix})

    for call in _func(up):
        name = call.func.attr  # type: ignore[attr-defined]
        table = tables.get(call.lineno) or _arg(call, 0)
        if name == "drop_table":
            add(
                "error",
                "drop-table",
                call,
                f"drops table {_arg(call, 0)!r} and all its data",
                "Back up first; prefer renaming/archiving, and drop in a later release once nothing uses it.",
            )
        elif name == "drop_column":
            col = _arg(call, 0) if call.func.value.id == "batch_op" else _arg(call, 1)  # type: ignore[attr-defined]
            add(
                "error",
                "drop-column",
                call,
                f"drops column {col!r} on {table!r}; its data is lost",
                "Expand/contract: stop using the column in one release, drop it in the next, after a backup.",
            )
        elif name == "add_column":
            col = _column_call(call.args[-1] if call.args else None)
            if col is not None:
                nullable = _const(_kw(col, "nullable"))
                has_default = _kw(col, "server_default") is not None
                cname = _arg(col, 0)
                if nullable is False and not has_default:
                    add(
                        "error",
                        "add-not-null-without-default",
                        call,
                        f"adds NOT NULL column {cname!r} to {table!r} without a server_default; fails if the "
                        "table "
                        "has rows",
                        "Add it nullable, backfill, then make it NOT NULL; or give it a server_default.",
                    )
        elif name == "alter_column":
            col = _arg(call, 0) if call.func.value.id == "batch_op" else _arg(call, 1)  # type: ignore[attr-defined]
            if _const(_kw(call, "nullable")) is False and _kw(call, "server_default") is None:
                add(
                    "warning",
                    "set-not-null",
                    call,
                    f"makes {table}.{col} NOT NULL; fails if any row is NULL",
                    "Backfill NULLs in the same migration (op.execute UPDATE ...) before altering.",
                )
            if _kw(call, "type_") is not None:
                add(
                    "warning",
                    "type-change",
                    call,
                    f"changes the type of {table}.{col}; may truncate or fail to cast",
                    "Check existing data fits the new type; on large tables this can lock writes.",
                )
            if _kw(call, "new_column_name") is not None:
                add(
                    "warning",
                    "rename-column",
                    call,
                    f"renames {table}.{col}; the running app version breaks",
                    "Add the new column, write both, migrate readers, then drop the old one.",
                )
        elif name == "rename_table":
            add(
                "warning",
                "rename-table",
                call,
                f"renames table {_arg(call, 0)!r}; the running app version breaks",
                "Deploy code that works with both names, or use a view during the switch.",
            )
        elif name == "execute":
            add(
                "info",
                "raw-sql",
                call,
                "runs raw SQL; review it by hand",
                "Make sure it is idempotent and reversible.",
            )
        elif name == "create_index":
            add(
                "info",
                "create-index",
                call,
                f"creates index on {table!r}; on a large PostgreSQL table this locks writes",
                "Use postgresql_concurrently=True inside an autocommit block for big tables.",
            )
        elif name in ("drop_constraint", "drop_index"):
            add(
                "info",
                name.replace("_", "-"),
                call,
                f"{name.replace('_', ' ')} {_arg(call, 0)!r}",
                "Check nothing relies on it (uniqueness, query performance).",
            )

    if down is None or all(
        isinstance(s, ast.Pass) or (isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant))
        for s in down.body
    ):
        findings.append(
            {
                "severity": "warning",
                "rule": "no-downgrade",
                "line": down.lineno if down else 0,
                "message": "downgrade() does nothing; this migration cannot be rolled back",
                "fix": "Write the reverse operations, or document why it is irreversible.",
            }
        )
    counts = {sev: sum(1 for f in findings if f["severity"] == sev) for sev in ("error", "warning", "info")}
    return {
        "file": filename,
        "revision": revision,
        "safe": counts["error"] == 0,
        "destructive": counts["error"] > 0,
        "counts": counts,
        "operations": len(_func(up)),
        "findings": findings,
    }


def review_file(path: Path) -> dict[str, Any]:
    return review_source(path.read_text(encoding="utf-8"), path.name)


# ---- Django migrations ------------------------------------------------------------------------------------

_DJANGO_RULES: dict[str, tuple[str, str, str]] = {
    # operation -> (severity, rule, fix); messages are built per call
    "DeleteModel": (
        "error",
        "drop-table",
        "Back up first; prefer archiving, and delete the model in a later release once nothing uses it.",
    ),
    "RemoveField": (
        "error",
        "drop-column",
        "Expand/contract: stop using the field in one release, remove it in the next, after a backup.",
    ),
    "AlterField": (
        "warning",
        "alter-field",
        "Check existing data fits the new type/nullability; on large tables this can lock writes.",
    ),
    "RenameField": (
        "warning",
        "rename-column",
        "Add the new field, write both, migrate readers, then remove the old one.",
    ),
    "RenameModel": (
        "warning",
        "rename-table",
        "Deploy code that works with both names, or use a view during the switch.",
    ),
    "AlterModelTable": (
        "warning",
        "rename-table",
        "Deploy code that works with both names, or use a view during the switch.",
    ),
    "RunSQL": ("info", "raw-sql", "Make sure it is idempotent and reversible (reverse_sql)."),
    "RunPython": ("info", "raw-code", "Make sure it is idempotent and reversible (reverse_code)."),
    "AddIndex": (
        "info",
        "create-index",
        "On a big PostgreSQL table use AddIndexConcurrently in a non-atomic migration.",
    ),
    "RemoveIndex": ("info", "drop-index", "Check nothing relies on it (query performance)."),
    "RemoveConstraint": ("info", "drop-constraint", "Check nothing relies on it (uniqueness)."),
}


def _django_ops(tree: ast.Module) -> list[ast.Call]:
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == "Migration":
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "operations" for t in stmt.targets)
                    and isinstance(stmt.value, ast.List | ast.Tuple)
                ):
                    return [e for e in stmt.value.elts if isinstance(e, ast.Call)]
    return []


def _op_name(call: ast.Call) -> str:
    f = call.func
    return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""


def review_django_source(source: str, filename: str = "<migration>") -> dict[str, Any]:
    """Static safety review of a Django migration (``operations = [migrations.X(...), ...]``)."""
    tree = ast.parse(source, filename)
    ops = _django_ops(tree)
    findings: list[dict[str, Any]] = []
    irreversible = False
    # tables created by this migration are empty, so adding NOT NULL fields to them is safe
    created = {str(_const(_kw(c, "name")) or _arg(c, 0)).lower() for c in ops if _op_name(c) == "CreateModel"}
    for call in ops:
        name = _op_name(call)
        model = _const(_kw(call, "model_name")) or _const(_kw(call, "name")) or _arg(call, 0)
        field = _const(_kw(call, "name")) if _kw(call, "model_name") is not None else None
        target = f"{model}.{field}" if field else str(model)
        if name == "AddField":
            fld = _kw(call, "field")
            if _const(_kw(call, "preserve_default")) is False:
                findings.append(
                    {
                        "severity": "warning",
                        "rule": "one-off-default",
                        "line": call.lineno,
                        "message": f"adds {target} with a one-off default for existing rows",
                        "fix": "Check the default is right for every existing row.",
                    }
                )
            elif (
                isinstance(fld, ast.Call)
                and str(model).lower() not in created
                and _const(_kw(fld, "null")) is not True
                and _kw(fld, "default") is None
            ):
                findings.append(
                    {
                        "severity": "error",
                        "rule": "add-not-null-without-default",
                        "line": call.lineno,
                        "message": f"adds NOT NULL field {target} without a default; "
                        "fails if the table has rows",
                        "fix": "Add it nullable, backfill, then make it NOT NULL; or give it a default.",
                    }
                )
            continue
        if name in ("RunPython", "RunSQL"):
            reverse = _kw(call, "reverse_code" if name == "RunPython" else "reverse_sql")
            if reverse is None and len(call.args) < 2:
                irreversible = True
        rule = _DJANGO_RULES.get(name)
        if rule is None:
            continue
        sev, rule_id, fix = rule
        verb = {
            "DeleteModel": f"deletes model {model} and all its data",
            "RemoveField": f"removes field {target}; its data is lost",
            "AlterField": f"alters field {target}; may change its type or nullability",
            "RenameField": f"renames field {model}.{_const(_kw(call, 'old_name'))}; "
            "the running app version breaks",
            "RenameModel": f"renames model {_const(_kw(call, 'old_name'))}; the running app version breaks",
            "AlterModelTable": f"renames the table of {model}; the running app version breaks",
            "RunSQL": "runs raw SQL; review it by hand",
            "RunPython": "runs Python code; review it by hand",
            "AddIndex": f"creates an index on {model}; on a large PostgreSQL table this locks writes",
            "RemoveIndex": f"drops an index on {model}",
            "RemoveConstraint": f"drops a constraint on {model}",
        }[name]
        findings.append({"severity": sev, "rule": rule_id, "line": call.lineno, "message": verb, "fix": fix})
    if irreversible:
        findings.append(
            {
                "severity": "warning",
                "rule": "no-downgrade",
                "line": 0,
                "message": "RunPython/RunSQL without a reverse; this migration cannot be rolled back",
                "fix": "Pass reverse_code / reverse_sql (migrations.RunPython.noop if nothing to undo).",
            }
        )
    counts = {sev: sum(1 for f in findings if f["severity"] == sev) for sev in ("error", "warning", "info")}
    stem = filename.rsplit("/", 1)[-1].removesuffix(".py")
    return {
        "file": filename,
        "revision": stem,
        "safe": counts["error"] == 0,
        "destructive": counts["error"] > 0,
        "counts": counts,
        "operations": len(ops),
        "findings": findings,
    }


def review_django_file(path: Path) -> dict[str, Any]:
    return review_django_source(path.read_text(encoding="utf-8"), path.name)


# ---- Knex migrations (Express pack) ------------------------------------------------------------------

_KNEX_TABLE = re.compile(r"knex\.schema\.(createTable|dropTable|alterTable|renameTable)\(\s*\"([^\"]+)\"")
_KNEX_STEP = re.compile(r"^\s*t\.(\w+)\((.*)\);?\s*$")


def _knex_up(source: str) -> list[tuple[int, str]]:
    """(line number, text) of the body of ``export async function up(knex)``."""
    lines = source.splitlines()
    out: list[tuple[int, str]] = []
    inside = False
    depth = 0
    for no, line in enumerate(lines, 1):
        if not inside:
            if re.match(r"\s*export\s+async\s+function\s+up\s*\(", line):
                inside = True
                depth = line.count("{") - line.count("}")
            continue
        depth += line.count("{") - line.count("}")
        if depth <= 0:
            break
        out.append((no, line))
    return out


def review_knex_source(source: str, filename: str = "<migration>") -> dict[str, Any]:
    """Static safety review of a Knex migration as rendered by the Express pack (one schema-builder call per
    line inside ``export async function up(knex)``)."""
    findings: list[dict[str, Any]] = []
    ops = 0
    table: str | None = None
    mode: str | None = None
    for no, line in _knex_up(source):
        m = _KNEX_TABLE.search(line)
        if m:
            ops += 1
            mode, table = m.group(1), m.group(2)
            if mode == "dropTable":
                findings.append(
                    {
                        "severity": "error",
                        "rule": "drop-table",
                        "line": no,
                        "message": f"drops table {table} and all its data",
                        "fix": "Back up first; prefer archiving, and drop the table in a later release.",
                    }
                )
            elif mode == "renameTable":
                findings.append(
                    {
                        "severity": "warning",
                        "rule": "rename-table",
                        "line": no,
                        "message": f"renames table {table}; the running app version breaks",
                        "fix": "Deploy code that works with both names, or use a view during the switch.",
                    }
                )
            continue
        if "knex.raw(" in line or "knex.schema.raw(" in line:
            ops += 1
            findings.append(
                {
                    "severity": "info",
                    "rule": "raw-sql",
                    "line": no,
                    "message": "runs raw SQL; review it by hand",
                    "fix": "Make sure it is idempotent and undone by down().",
                }
            )
            continue
        step = _KNEX_STEP.match(line)
        if not step or mode != "alterTable":
            continue
        ops += 1
        method, rest = step.group(1), step.group(2)
        col = re.match(r"\s*\"([^\"]+)\"", rest)
        target = f"{table}.{col.group(1)}" if col else str(table)
        if method in ("dropColumn", "dropColumns"):
            findings.append(
                {
                    "severity": "error",
                    "rule": "drop-column",
                    "line": no,
                    "message": f"drops column {target}; its data is lost",
                    "fix": "Expand/contract: stop using the column in one release, drop it in the next, after a "
                    "backup.",
                }
            )
        elif method == "renameColumn":
            findings.append(
                {
                    "severity": "warning",
                    "rule": "rename-column",
                    "line": no,
                    "message": f"renames column {target}; the running app version breaks",
                    "fix": "Add the new column, write both, migrate readers, then remove the old one.",
                }
            )
        elif ".alter()" in line:
            findings.append(
                {
                    "severity": "warning",
                    "rule": "alter-field",
                    "line": no,
                    "message": f"alters column {target}; may change its type or nullability",
                    "fix": "Check existing data fits the new type/nullability; on large tables this can lock "
                    "writes.",
                }
            )
        elif method in ("index", "unique"):
            findings.append(
                {
                    "severity": "info",
                    "rule": "create-index",
                    "line": no,
                    "message": f"creates an index on {table}; on a large PostgreSQL table this locks writes",
                    "fix": "On a big table create the index CONCURRENTLY in a raw migration.",
                }
            )
        elif method in ("dropIndex", "dropUnique"):
            findings.append(
                {
                    "severity": "info",
                    "rule": "drop-index",
                    "line": no,
                    "message": f"drops an index on {table}",
                    "fix": "Check nothing relies on it (query performance, uniqueness).",
                }
            )
        elif ".notNullable()" in line and ".defaultTo(" not in line and method != "increments":
            findings.append(
                {
                    "severity": "error",
                    "rule": "add-not-null-without-default",
                    "line": no,
                    "message": f"adds NOT NULL column {target} without a default; fails if the table has rows",
                    "fix": "Add it nullable, backfill, then make it NOT NULL; or give it a default.",
                }
            )
    counts = {sev: sum(1 for f in findings if f["severity"] == sev) for sev in ("error", "warning", "info")}
    stem = filename.replace("\\", "/").rsplit("/", 1)[-1].removesuffix(".mjs")
    return {
        "file": filename,
        "revision": stem,
        "safe": counts["error"] == 0,
        "destructive": counts["error"] > 0,
        "counts": counts,
        "operations": ops,
        "findings": findings,
    }


def review_knex_file(path: Path) -> dict[str, Any]:
    return review_knex_source(path.read_text(encoding="utf-8"), path.name)
