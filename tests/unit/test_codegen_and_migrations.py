from __future__ import annotations

from pathlib import Path

import pytest

from sdlc_forge.core.codegen import CodeWriter, GenFile, merge_regions
from sdlc_forge.core.errors import PolicyError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity
from sdlc_forge.services import codegen_python as cg
from sdlc_forge.services import datamodel
from sdlc_forge.services.migration_review import review_source

# ---- code writer ----------------------------------------------------------------------


def test_writer_create_update_conflict_and_once(workspace: Workspace) -> None:
    w = CodeWriter(workspace, "demo")
    r = w.write([GenFile("a.py", "v1\n"), GenFile("svc.py", "mine\n", "once")])
    assert r.created == ["a.py", "svc.py"]

    w = CodeWriter(workspace, "demo")  # reload manifest from disk
    r = w.write([GenFile("a.py", "v2\n"), GenFile("svc.py", "theirs\n", "once")])
    assert r.updated == ["a.py"] and r.kept == ["svc.py"]
    assert workspace.project_path("demo", "svc.py").read_text(encoding="utf-8") == "mine\n"

    path = workspace.project_path("demo", "a.py")
    path.write_text("hand edited\n", encoding="utf-8")
    r = CodeWriter(workspace, "demo").write([GenFile("a.py", "v3\n")])
    assert r.conflicts == ["a.py"] and path.read_text(encoding="utf-8") == "hand edited\n"
    r = CodeWriter(workspace, "demo").write([GenFile("a.py", "v3\n")], force=True)
    assert r.updated == ["a.py"] and path.read_text(encoding="utf-8") == "v3\n"


def test_writer_dry_run_writes_nothing(workspace: Workspace) -> None:
    r = CodeWriter(workspace, "demo").write([GenFile("x.py", "print(1)\n")], dry_run=True)
    assert r.created == ["x.py"] and "+print(1)" in r.diffs["x.py"]
    assert not workspace.project_path("demo", "x.py").exists()


def test_region_merge_keeps_user_code(workspace: Workspace) -> None:
    gen1 = "header\n# sdlc-forge:begin imports\nimport a\n# sdlc-forge:end imports\n"
    CodeWriter(workspace, "demo").write([GenFile("m.py", gen1)])
    path = workspace.project_path("demo", "m.py")
    path.write_text(gen1 + "def mine():\n    return 1\n", encoding="utf-8")
    gen2 = "header\n# sdlc-forge:begin imports\nimport a\nimport b\n# sdlc-forge:end imports\n"
    r = CodeWriter(workspace, "demo").write([GenFile("m.py", gen2)])
    text = path.read_text(encoding="utf-8")
    assert r.merged == ["m.py"] and "import b" in text and "def mine()" in text
    assert merge_regions("no markers", gen2) is None


# ---- runner venv interpreter ------------------------------------------------------------


def test_runner_accepts_only_project_venv_python(
    runner: Runner, workspace: Workspace, tmp_path: Path
) -> None:
    venv_py = Runner.venv_python(workspace.resolve("p/backend/.venv"))
    venv_py.parent.mkdir(parents=True)
    venv_py.write_bytes(b"")
    resolved, _ = runner.check([str(venv_py), "-m", "pytest"])
    assert resolved == str(venv_py)
    with pytest.raises(PolicyError, match="-c"):
        runner.check([str(venv_py), "-c", "print(1)"])
    other = workspace.resolve("p/tools/python.exe")
    other.parent.mkdir(parents=True)
    other.write_bytes(b"")
    with pytest.raises(PolicyError, match="virtualenv"):
        runner.check([str(other), "x.py"])
    outside = Runner.venv_python(tmp_path / "elsewhere" / ".venv")
    outside.parent.mkdir(parents=True)
    outside.write_bytes(b"")
    with pytest.raises(PolicyError, match="inside the workspace"):
        runner.check([str(outside), "x.py"])
    with pytest.raises(PolicyError):
        runner.check(["relative/.venv/Scripts/python", "x.py"])


# ---- migration review ---------------------------------------------------------------------

HEADER = 'revision = "abc123"\ndown_revision = None\nimport sqlalchemy as sa\nfrom alembic import op\n'


def test_review_flags_destructive_operations() -> None:
    src = (
        HEADER
        + """
def upgrade():
    op.drop_table("legacy")
    op.drop_column("orders", "note")
    op.add_column("orders", sa.Column("total", sa.Integer(), nullable=False))
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("nickname")
        batch_op.alter_column("email", nullable=False)
        batch_op.alter_column("age", type_=sa.SmallInteger())
    op.rename_table("a", "b")

def downgrade():
    pass
"""
    )
    r = review_source(src)
    rules = [f["rule"] for f in r["findings"]]
    assert r["destructive"] and not r["safe"] and r["revision"] == "abc123"
    assert rules.count("drop-column") == 2 and "drop-table" in rules
    assert "add-not-null-without-default" in rules and "set-not-null" in rules
    assert "type-change" in rules and "rename-table" in rules and "no-downgrade" in rules
    batch_drop = next(f for f in r["findings"] if f["rule"] == "drop-column" and "nickname" in f["message"])
    assert "'users'" in batch_drop["message"]


def test_review_safe_migration() -> None:
    src = (
        HEADER
        + """
def upgrade():
    op.create_table("t", sa.Column("id", sa.Integer(), primary_key=True))
    op.add_column("t", sa.Column("x", sa.String(10), nullable=True))
    op.add_column("t", sa.Column("y", sa.Integer(), nullable=False, server_default="0"))

def downgrade():
    op.drop_column("t", "y")
    op.drop_column("t", "x")
    op.drop_table("t")
"""
    )
    r = review_source(src)
    assert r["safe"] and r["counts"]["error"] == 0 and r["counts"]["warning"] == 0
    assert r["operations"] == 3


# ---- ownership and many-to-many helpers ------------------------------------------------


def _entity(name: str, fields: list[dict], relations: list[dict] | None = None) -> DataEntity:
    rels = [{"kind": "many_to_one", "required": True, "on_delete": "restrict", **r} for r in relations or []]
    return DataEntity(name=name, table_name=datamodel.default_table(name), fields=fields, relations=rels)


def test_owner_relation_and_bypass_roles() -> None:
    role = {"name": "role", "type": "enum", "enum_values": ["member", "editor", "admin"], "default": "member"}
    user = _entity("User", [role])
    note = _entity(
        "Note",
        [],
        [{"name": "reviewer", "target": "User"}, {"name": "author", "target": "User"}],
    )
    tag = _entity("Tag", [], [{"name": "notes", "target": "Note", "kind": "many_to_many"}])
    by_name = {e.name: e for e in (user, note, tag)}
    assert cg.owner_relation(note, by_name)["name"] == "author"  # a conventional owner name wins
    assert cg.owner_relation(tag, by_name) is None and cg.owner_relation(user, by_name) is None
    # 'admin' always bypasses; other roles only when the design grants them extra rights
    assert cg.owner_bypass_roles([user, note], []) == ["admin"]
    eps = [ApiEndpoint(method="DELETE", path="/x/{id}", operation_id="x", roles=["editor", "member"])]
    assert cg.owner_bypass_roles([user, note], eps) == ["editor", "admin"]
    assert cg.ownership_rules([user, note, tag], []) == {"Note": ("author_id", ["admin"])}
    text = cg.build_ownership({"Note": ("author_id", ["admin"])})
    assert "'Note': OwnerRule(column='author_id', bypass_roles=frozenset({'admin'}))" in text
    assert "OWNERSHIP: dict[str, OwnerRule] = {}" in cg.build_ownership({})


def test_many_to_many_ids_field_names() -> None:
    assert datamodel.singularize("products") == "product"
    assert datamodel.singularize("categories") == "category"
    assert datamodel.singularize("boxes") == "box"
    assert datamodel.singularize("staff") == "staff"
    assert datamodel.m2m_ids_field({"name": "categories"}) == "category_ids"
