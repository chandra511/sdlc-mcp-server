"""Exercise the server through a real MCP client session (in memory)."""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from sdlc_forge.app import App, build_app
from sdlc_forge.config import load_settings
from sdlc_forge.core.toolsets import PROFILES

CORE_TOOLS = {
    "server_info",
    "doctor",
    "toolsets_list",
    "toolsets_profiles",
    "toolsets_enable",
    "toolsets_disable",
    "audit_query",
    "run_log",
    "logs_prune",
}


def _data(res: Any) -> Any:
    assert not res.is_error, res.content
    sc = res.structured_content
    # list-returning tools are wrapped as {"result": [...]}
    if isinstance(sc, dict) and set(sc) == {"result"}:
        return sc["result"]
    return sc


async def test_lists_core_tools_with_schemas(app: App) -> None:
    async with Client(app.server) as client:
        tools = (await client.list_tools()).tools
        names = {t.name for t in tools}
        assert names >= CORE_TOOLS
        for t in tools:
            assert t.description, f"{t.name} has no description"
            assert t.input_schema["type"] == "object"
        by_name = {t.name: t for t in tools}
        assert by_name["logs_prune"].annotations.destructive_hint is True
        assert by_name["server_info"].annotations.read_only_hint is True


async def test_server_info(app: App) -> None:
    async with Client(app.server) as client:
        info = _data(await client.call_tool("server_info", {}))
        assert info["name"] == "sdlc-forge"
        assert info["database"]["revision"] == info["database"]["head"]
        assert info["workspace_root"] == str(app.workspace.root)
        assert "git" in info["allowed_commands"]


async def test_toolsets_enable_disable(app: App) -> None:
    async with Client(app.server) as client:
        listing = _data(await client.call_tool("toolsets_list", {}))
        by = {t["name"]: t for t in listing}
        assert by["core"]["status"] == "available" and by["core"]["enabled"]
        assert all(t["status"] == "available" for t in listing)  # every planned toolset is implemented

        res = _data(await client.call_tool("toolsets_disable", {"names": ["docs"]}))
        assert "docs" in res["disabled_now"]
        res = _data(await client.call_tool("toolsets_enable", {"names": ["docs"]}))
        assert res["enabled_now"] == ["docs"]

        bad = await client.call_tool("toolsets_disable", {"names": ["core"]})
        assert bad.is_error and "cannot be disabled" in bad.content[0].text
        bad = await client.call_tool("toolsets_enable", {"names": ["nope"]})
        assert bad.is_error and "unknown toolset" in bad.content[0].text


async def test_toolset_tools_appear_and_disappear(app: App) -> None:
    @app.toolsets.tool("planning", read_only=True)
    def planning_ping() -> str:
        """test tool"""
        return "pong"

    async with Client(app.server) as c:
        assert "planning_ping" in {t.name for t in (await c.list_tools()).tools}
        await c.call_tool("toolsets_disable", {"names": ["planning"]})
        assert "planning_ping" not in {t.name for t in (await c.list_tools()).tools}
        await c.call_tool("toolsets_enable", {"names": ["planning"]})
        res = await c.call_tool("planning_ping", {})
        assert not res.is_error


async def test_toolset_profiles(tmp_path: Path) -> None:
    """A profile loads one stage's toolsets; the others can be added (and removed) while connected."""
    app = build_app(
        load_settings(workspace_root=tmp_path / "ws", toolsets=["@plan"], toolsets_follow_phase=False)
    )
    try:
        assert app.toolsets.enabled == {"core", *PROFILES["plan"]}
        async with Client(app.server) as c:
            names = {t.name for t in (await c.list_tools()).tools}
            assert "requirement_add" in names and "deploy" not in names and "backend_generate" not in names
            info = _data(await c.call_tool("toolsets_profiles", {}))
            assert info["profiles"]["@plan"]["tools"] == len(names)
            assert info["profiles"]["@all"]["tools"] > info["profiles"]["@build"]["tools"] > len(names)
            res = _data(await c.call_tool("toolsets_enable", {"names": ["@operate"]}))
            assert "deploy" in res["enabled_now"] and "deploy" in {
                t.name for t in (await c.list_tools()).tools
            }
            bad = await c.call_tool("toolsets_enable", {"names": ["@nope"]})
            assert bad.is_error and "@operate" in bad.content[0].text
            res = _data(await c.call_tool("toolsets_disable", {"names": ["@all"]}))
            assert res["enabled"] == ["core"]  # core stays on
            listing = _data(await c.call_tool("toolsets_list", {}))
            assert {t["name"]: t["profiles"] for t in listing}["deploy"] == ["@operate", "@all"]
    finally:
        app.db.dispose()


async def test_audit_records_calls_redacted(app: App) -> None:
    async with Client(app.server) as client:
        await client.call_tool("server_info", {})
        await client.call_tool("run_log", {"run_id": "not-a-ulid", "password": "hunter22"})
        rows = _data(await client.call_tool("audit_query", {"limit": 10}))
        tools = [r["tool"] for r in rows]
        assert "server_info" in tools and "run_log" in tools
        failed = next(r for r in rows if r["tool"] == "run_log")
        assert failed["outcome"] == "error"
        assert "hunter22" not in str(failed)
        ok = next(r for r in rows if r["tool"] == "server_info")
        assert ok["outcome"] == "ok" and ok["result_sha256"]


async def test_logs_prune_confirmation_flow(app: App) -> None:
    async with Client(app.server) as client:
        logs = app.settings.logs_dir
        old = logs / "run-01ARZ3NDEKTSV4RRFFQ69G5FAV.log"
        old.write_text("old", encoding="utf-8")
        past = time.time() - 30 * 86400
        os.utime(old, (past, past))

        first = _data(await client.call_tool("logs_prune", {"older_than_days": 7}))
        assert first["status"] == "confirmation_required" and old.exists()
        token = first["confirm_token"]

        wrong = await client.call_tool("logs_prune", {"older_than_days": 1, "confirm_token": token})
        assert wrong.is_error and "different" in wrong.content[0].text
        assert old.exists()

        again = _data(await client.call_tool("logs_prune", {"older_than_days": 7}))
        done = _data(
            await client.call_tool(
                "logs_prune", {"older_than_days": 7, "confirm_token": again["confirm_token"]}
            )
        )
        assert done == {"status": "done", "deleted": 1} and not old.exists()


async def test_run_log_reads_runner_output(app: App) -> None:
    async with Client(app.server) as client:
        res = await app.runner.run(["python", "--version"], cwd=app.workspace.root)
        out = _data(await client.call_tool("run_log", {"run_id": res.run_id}))
        assert any("Python" in line for line in out["lines"])


async def test_doctor_structure(app: App) -> None:
    async with Client(app.server) as client:
        report = _data(await client.call_tool("doctor", {"include_optional": False}))
        names = {c["name"] for c in report["checks"]}
        assert {"python", "git", "docker-daemon"} <= names
        assert report["database"]["up_to_date"] is True
        assert all(c["required"] for c in report["checks"])


async def test_resources_and_prompts(app: App) -> None:
    async with Client(app.server) as client:
        idx = await client.read_resource("sdlc://standards")
        assert "definition-of-done" in idx.contents[0].text
        dod = await client.read_resource("sdlc://standards/definition-of-done")
        assert "Definition of Done" in dod.contents[0].text
        info = await client.read_resource("sdlc://server/info")
        assert "toolsets" in info.contents[0].text
        prompt = await client.get_prompt("getting_started", {"goal": "ship a todo app"})
        assert "ship a todo app" in prompt.messages[0].content.text


async def test_stdio_transport_end_to_end(tmp_path: Path) -> None:
    """Launch the real CLI over stdio, the way an MCP client runs it."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("SDLC_")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "sdlc_forge", "serve", "--workspace", str(tmp_path / "ws")],
        env=env,
    )
    async with Client(params) as c:
        assert c.server_info and c.server_info.name == "sdlc-forge"
        names = {t.name for t in (await c.list_tools()).tools}
        assert names >= CORE_TOOLS
        info = _data(await c.call_tool("server_info", {}))
        assert Path(info["workspace_root"]) == (tmp_path / "ws").resolve()
