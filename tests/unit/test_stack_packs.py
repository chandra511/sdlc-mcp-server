"""Stack packs: the registry, the Django pack's migration commands and the Django migration review."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Project
from sdlc_forge.services import codegen_django as dj
from sdlc_forge.services import packs
from sdlc_forge.services.migration_review import review_django_source
from sdlc_forge.services.packs.base import BackendPack
from sdlc_forge.services.packs.frontend_base import js_args
from sdlc_forge.services.projects import STACK_PRESETS


def _project(stack: dict[str, Any] | None) -> Project:
    return cast(Project, SimpleNamespace(stack=stack))


def test_registry_selects_pack_from_preset() -> None:
    assert set(packs.BACKEND_PACKS) == {"fastapi", "django", "express"}
    assert all(isinstance(p, BackendPack) for p in packs.BACKEND_PACKS.values())
    assert packs.backend_pack(_project(None)).framework == "fastapi"  # projects from before packs existed
    for name, preset in STACK_PRESETS.items():
        project = _project({k: v for k, v in preset.items() if k not in ("description", "status")})
        assert packs.backend_pack(project).framework == preset["backend"]["framework"], name
    assert {"django-react-postgres", "django-postgres-api"} <= set(STACK_PRESETS)
    with pytest.raises(SDLCError, match="no backend pack for framework 'rails'"):
        packs.pack_for_framework("rails")


def test_every_pack_describes_itself_and_its_governance_markers() -> None:
    for pack in packs.BACKEND_PACKS.values():
        d = pack.describe()
        assert d["framework"] == pack.framework and d["title"]
        assert set(pack.governance) >= {"authentication", "headers", "validation", "errors", "logging"}
        e2e = pack.e2e_commands()
        assert e2e["migrate"] and any("{port}" in a for a in e2e["serve"])


def test_django_migration_commands(tmp_path: Path) -> None:
    pack = packs.pack_for_framework("django")
    url = "sqlite:///./dev.db"
    create = pack.mig_create(url, "Add order notes!", autogenerate=True)
    assert create.args == ["manage.py", "makemigrations", "app", "--name", "add_order_notes", "--noinput"]
    assert create.env["DATABASE_URL"] == url
    assert pack.mig_create(url, "data fix", autogenerate=False).args[-1] == "--empty"
    assert pack.mig_upgrade(url, "head").args == ["manage.py", "migrate", "--noinput"]
    assert pack.mig_upgrade(url, "0002_x").args == ["manage.py", "migrate", "app", "0002_x", "--noinput"]

    mig = tmp_path / "app" / "migrations"
    mig.mkdir(parents=True)
    for name in ("__init__", "0001_initial", "0002_notes", "0003_tags"):
        (mig / f"{name}.py").write_text("", encoding="utf-8")
    assert [p.name for p in pack.migration_files(tmp_path)] == [
        "0001_initial.py",
        "0002_notes.py",
        "0003_tags.py",
    ]
    assert pack.revision_of(mig / "0002_notes.py") == "0002_notes"
    assert pack.mig_downgrade(url, "base", tmp_path, "0003_tags").args[3] == "zero"
    assert pack.mig_downgrade(url, "-1", tmp_path, "0003_tags").args[3] == "0002_notes"
    assert pack.mig_downgrade(url, "-5", tmp_path, "0003_tags").args[3] == "zero"

    out = "app\n [X] 0001_initial\n [X] 0002_notes\n [ ] 0003_tags\n"
    assert pack.parse_status([out]) == ("0002_notes", ["0003_tags"])
    assert pack.parse_status(["app\n (no migrations)\n"]) == (None, [])
    assert [p.name for p in pack.pending(tmp_path, "0002_notes")] == ["0003_tags.py"]
    assert pack.no_changes("No changes detected in app 'app'")


def test_django_review_flags_destructive_operations() -> None:
    src = """
from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("app", "0001_initial")]
    operations = [
        migrations.DeleteModel(name="Legacy"),
        migrations.RemoveField(model_name="order", name="note"),
        migrations.AddField(model_name="order", name="total", field=models.IntegerField()),
        migrations.AlterField(model_name="user", name="email", field=models.CharField(max_length=10)),
        migrations.RenameModel(old_name="Thing", new_name="Item"),
        migrations.RunPython(lambda apps, schema: None),
    ]
"""
    r = review_django_source(src, "app/migrations/0002_cleanup.py")
    rules = [f["rule"] for f in r["findings"]]
    assert r["destructive"] and not r["safe"] and r["revision"] == "0002_cleanup"
    assert {
        "drop-table",
        "drop-column",
        "add-not-null-without-default",
        "alter-field",
        "rename-table",
    } <= set(rules)
    assert "no-downgrade" in rules and r["operations"] == 6


def test_django_review_safe_initial_migration() -> None:
    src = """
from django.db import migrations, models

class Migration(migrations.Migration):
    initial = True
    operations = [
        migrations.CreateModel(name="Order", fields=[("id", models.AutoField(primary_key=True))]),
        migrations.AddField(model_name="order", name="qty", field=models.IntegerField()),
        migrations.AddField(model_name="tag", name="label", field=models.CharField(max_length=5, null=True)),
        migrations.RunPython(lambda a, s: None, migrations.RunPython.noop),
    ]
"""
    r = review_django_source(src, "0001_initial.py")
    assert r["safe"] and r["counts"]["error"] == 0 and r["counts"]["warning"] == 0, r["findings"]


def test_import_lines_wrap_like_isort() -> None:
    assert dj.import_line("app.x", ["A", "B"]) == "from app.x import A, B"
    names = [f"VeryLongSerializerName{i}" for i in range(6)]
    wrapped = dj.import_line("app.serializers.order", names)
    assert wrapped.startswith("from app.serializers.order import (\n    VeryLongSerializerName0,\n")
    assert wrapped.endswith("    VeryLongSerializerName5,\n)")


def test_e2e_starter_arguments_per_pack() -> None:
    fastapi = packs.pack_for_framework("fastapi").e2e_commands()
    assert js_args(fastapi["serve"]).endswith('"--port", port]')
    django = packs.pack_for_framework("django").e2e_commands()
    assert js_args(django["serve"]) == '["manage.py", "runserver", `127.0.0.1:${port}`, "--noreload"]'


# ---- frontend packs ---------------------------------------------------------------------------------


def test_frontend_pack_registry() -> None:
    assert set(packs.FRONTEND_PACKS) == {"react", "nextjs"}
    for preset in STACK_PRESETS.values():
        if preset["frontend"]:
            assert packs.frontend_pack_for_framework(preset["frontend"]["framework"])
    react, nextjs = packs.FRONTEND_PACKS["react"], packs.FRONTEND_PACKS["nextjs"]
    # frontend_scaffold records the scaffold name; it resolves to the same pack
    assert packs.frontend_pack_for_framework("react-vite") is react
    assert packs.frontend_pack_for_framework(None) is react
    with pytest.raises(SDLCError, match="no frontend pack"):
        packs.frontend_pack_for_framework("angular")
    api_only = cast(Project, SimpleNamespace(stack={"frontend": None}))
    assert packs.frontend_pack(api_only) is react
    assert (
        packs.frontend_pack(cast(Project, SimpleNamespace(stack={"frontend": {"framework": "nextjs"}})))
        is nextjs
    )


def test_frontend_packs_runtime_contract() -> None:
    react, nextjs = packs.FRONTEND_PACKS["react"], packs.FRONTEND_PACKS["nextjs"]
    assert react.container_env("http://backend:8000") == {}  # nginx.conf proxies to backend:8000
    assert nextjs.container_env("http://api:9000") == {"BACKEND_URL": "http://api:9000"}
    assert react.container_writable == ("/tmp",)
    assert "/app/.next/cache" in nextjs.container_writable
    assert react.dev_command(5200) == [
        "npm",
        "run",
        "dev",
        "--",
        "--port",
        "5200",
        "--strictPort",
        "--host",
        "127.0.0.1",
    ]
    assert nextjs.dev_command(3100) == [
        "npm",
        "run",
        "dev",
        "--",
        "--port",
        "3100",
        "--hostname",
        "127.0.0.1",
    ]
    assert [name for name, _ in nextjs.ci_steps] == [name for name, _ in react.ci_steps]
    assert {react.build_dir, nextjs.build_dir} == {"dist", ".next"}
    for p in (react, nextjs):
        assert p.describe()["framework"] == p.framework


def test_frontend_static_files_layer_templates() -> None:
    nextjs = packs.FRONTEND_PACKS["nextjs"]
    backend = packs.pack_for_framework("fastapi")
    ctx = nextjs.context(
        cast(Project, SimpleNamespace(name="Bakery", slug="bakery", version="0.1.0")),
        backend.e2e_commands(),
        backend.e2e_runtime_js(),
    )
    files = {f.path: f for f in nextjs.static_files(ctx)}
    # common files (shared with React) plus the Next.js ones; nothing from the React pack
    assert "frontend/src/meta.ts" in files and "frontend/e2e/app.spec.ts" in files
    assert "frontend/src/proxy.ts" in files and "frontend/src/app/[entity]/[id]/edit/page.tsx" in files
    assert "frontend/nginx.conf" not in files and "frontend/vite.config.ts" not in files
    assert "frontend/.gitignore" in files and ".next/" in files["frontend/.gitignore"].content
    assert '"name": "bakery-frontend"' in files["frontend/package.json"].content
    assert "{{" not in files["frontend/playwright.config.ts"].content
    starter = files["frontend/e2e/start-backend.mjs"].content
    assert "{{" not in starter and backend.e2e_runtime_js() in starter
    assert all(f.mode == "owned" for f in files.values())
