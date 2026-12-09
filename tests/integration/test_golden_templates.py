"""Golden tests: every stack pack generates the same files from the same design as the committed snapshots.

Each case creates a project from a preset, applies the shared design (the entities and endpoints of the
phase 3 tests), scaffolds and generates the backend (with auth) and, for full-stack presets, the frontend.
The generated tree is compared file by file with ``tests/golden/<preset>/``, so a template change shows up
as a reviewable diff of the snapshots.

After an intended template change, refresh the snapshots and review the diff before committing:

    $env:SDLC_UPDATE_GOLDEN = "1"; .venv\\Scripts\\python -m pytest tests/integration/test_golden_templates.py
"""

from __future__ import annotations

import difflib
import os
import re
import shutil
from pathlib import Path

import pytest
from mcp import Client

from sdlc_forge.app import App

from .test_phase3_backend import ENTITIES, call

GOLDEN = Path(__file__).resolve().parent.parent / "golden"
UPDATE = os.environ.get("SDLC_UPDATE_GOLDEN") == "1"

PRESETS = (
    "fastapi-react-postgres",
    "django-react-postgres",
    "express-react-postgres",
    "fastapi-nextjs-postgres",
)

# Not part of a snapshot: local state, secrets, installed packages, and files that differ per run.
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".sdlc", "dist", ".next"}
SKIP_DIRS |= {".ruff_cache", ".mypy_cache", ".pytest_cache"}
SKIP_FILES = {".env", "dev.db", "package-lock.json"}


def _generated(root: Path) -> dict[str, str]:
    files: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or SKIP_DIRS & set(rel.parts) or path.name in SKIP_FILES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            text = f"<binary, {path.stat().st_size} bytes>\n"
        files[rel.as_posix()] = _normalize(text)
    return files


_VOLATILE = (
    # dates and times written into docs and migration headers
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(\.\d+)?([+-]\d{2}:?\d{2}|Z)?"), "<datetime>"),
    (re.compile(r"\b20\d{2}-\d{2}-\d{2}\b"), "<date>"),
    # Alembic revision ids (12 hex characters)
    (re.compile(r"\b[0-9a-f]{12}\b"), "<revision>"),
)


def _normalize(text: str) -> str:
    text = text.replace("\r\n", "\n")
    for pattern, repl in _VOLATILE:
        text = pattern.sub(repl, text)
    return text


async def _generate(c: Client, preset: str) -> str:
    slug = (await call(c, "project_create", name="Bakery", init_git=False, stack_preset=preset))["slug"]
    await call(c, "data_model_define", project=slug, entities=ENTITIES)
    await call(c, "api_crud_design", project=slug, entity="Order")
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"], auth_required=False
    )
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["create", "delete"], roles=["staff"]
    )
    await call(c, "api_crud_design", project=slug, entity="Tag")
    await call(
        c,
        "api_design",
        project=slug,
        endpoints=[
            {
                "method": "POST",
                "path": "/api/v1/orders/{order_id}/pay",
                "summary": "Pay",
                "response": "Order.read",
            }
        ],
    )
    await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
    await call(c, "backend_add_auth", project=slug)
    if "-react-" in preset or "-nextjs-" in preset:
        await call(c, "frontend_scaffold", project=slug)
    return slug


def _write(target: Path, files: dict[str, str]) -> None:
    if target.exists():
        shutil.rmtree(target)
    for rel, text in files.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


@pytest.mark.parametrize("preset", PRESETS)
async def test_generated_files_match_golden(app: App, preset: str) -> None:
    async with Client(app.server) as c:
        slug = await _generate(c, preset)
    actual = _generated(app.workspace.project_dir(slug))
    target = GOLDEN / preset
    if UPDATE:
        _write(target, actual)
        return
    assert target.is_dir(), f"no snapshot for {preset}; run with SDLC_UPDATE_GOLDEN=1 and review it"
    expected = {
        p.relative_to(target).as_posix(): p.read_text(encoding="utf-8")
        for p in sorted(target.rglob("*"))
        if p.is_file() and not SKIP_DIRS & set(p.relative_to(target).parts)
    }
    added, removed = sorted(set(actual) - set(expected)), sorted(set(expected) - set(actual))
    changed = [rel for rel in sorted(set(actual) & set(expected)) if actual[rel] != expected[rel]]
    if added or removed or changed:
        diffs = [
            "".join(
                difflib.unified_diff(
                    expected[rel].splitlines(keepends=True),
                    actual[rel].splitlines(keepends=True),
                    f"golden/{rel}",
                    f"generated/{rel}",
                )
            )[:3000]
            for rel in changed[:5]
        ]
        pytest.fail(
            f"{preset}: generated files differ from tests/golden/{preset} "
            f"(added {added[:10]}, removed {removed[:10]}, changed {changed[:20]}).\n"
            "If the template change is intended, re-run with SDLC_UPDATE_GOLDEN=1 and review the diff.\n\n"
            + "\n".join(diffs)
        )
