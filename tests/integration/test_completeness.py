"""Checks that keep the server honest about what is finished: stubbed endpoints block the gates, the sample
config enables the same toolsets as the defaults, and docs/tools.md lists every tool."""

from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.config import DEFAULT_TOOLSETS
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services.common import get_project

from .test_phase3_backend import call
from .test_phase5_quality import write_stubbed_endpoints

ROOT = Path(__file__).resolve().parents[2]


async def test_a_stubbed_endpoint_blocks_until_it_is_written(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Stub Check", init_git=False))["slug"]
        with app.db.session() as s:
            ok, evidence = ev.endpoints_implemented(s, get_project(s, slug))
        assert ok and evidence["detail"] == "no backend yet"
        await call(
            c,
            "data_model_define",
            project=slug,
            entities=[{"name": "Note", "fields": [{"name": "body", "type": "text"}]}],
        )
        await call(c, "api_crud_design", project=slug, entity="Note")
        await call(
            c,
            "api_design",
            project=slug,
            endpoints=[
                {"method": "POST", "path": "/api/v1/notes/{note_id}/archive", "summary": "Archive a note"}
            ],
        )
        for tool in ("backend_scaffold", "backend_add_auth", "backend_generate"):
            await call(c, tool, project=slug)
        with app.db.session() as s:
            ok, evidence = ev.endpoints_implemented(s, get_project(s, slug))
        assert not ok and evidence["stubbed_endpoints"] == 1, evidence
        where = evidence["where"][0]
        gate = await call(c, "lifecycle_gates", project=slug)
        assert "endpoints-implemented" in str(gate)

        # the agent writes the endpoint: the marker goes, the check passes
        path = app.workspace.project_dir(slug) / "backend" / where.split(":")[0]
        # a comment-only edit does not count; replacing the refusing line does
        text = path.read_text(encoding="utf-8").replace("# TODO: implement", "# implemented")
        path.write_text(text, encoding="utf-8")
        with app.db.session() as s:
            assert not ev.endpoints_implemented(s, get_project(s, slug))[0]
        write_stubbed_endpoints(app, slug)
        with app.db.session() as s:
            assert ev.endpoints_implemented(s, get_project(s, slug))[0]


def test_sample_config_offers_every_default_toolset() -> None:
    text = (ROOT / "sdlc-forge.toml").read_text(encoding="utf-8")
    assert "toolsets" not in tomllib.loads(text)["server"], "leave toolsets unset so the defaults apply"
    listed = text[text.index("# toolsets = [") :].split("]")[0]
    for name in DEFAULT_TOOLSETS:
        assert f'"{name}"' in listed, f"{name} missing from the commented list in sdlc-forge.toml"


def test_tool_reference_is_current() -> None:
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "tool_reference.py"), "--check"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr


async def test_patterns_that_can_backtrack_exponentially_are_refused(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Pattern Check", init_git=False))["slug"]
        field = {"name": "code", "type": "string", "pattern": "([a-z]+)+", "example": "abc"}
        out = await call(c, "data_model_define", project=slug, entities=[{"name": "Item", "fields": [field]}])
        issues = out.get("issues") or out.get("validation", {}).get("issues") or []
        if not issues:
            issues = (await call(c, "data_model_validate", project=slug))["issues"]
        assert any(i["rule"] == "unsafe-pattern" for i in issues), issues
        ok = {**field, "pattern": "[A-Z]{2}[0-9]{4}", "example": "AB1234"}
        await call(
            c, "data_model_define", project=slug, entities=[{"name": "Item", "fields": [ok]}], replace=True
        )
        issues = (await call(c, "data_model_validate", project=slug))["issues"]
        assert not any(i["rule"] == "unsafe-pattern" for i in issues), issues
