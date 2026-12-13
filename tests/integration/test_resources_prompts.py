"""The guided-workflow prompts, the quality/release/environment resources, templates, playbooks, and the
resource-updated events sent after state-changing tools."""

from __future__ import annotations

import json
import re

import anyio
from mcp import Client
from mcp.client.subscriptions import ResourceUpdated

from sdlc_forge.app import App
from sdlc_forge.core import notify
from sdlc_forge.db.models import TestRun
from sdlc_forge.services import findings
from sdlc_forge.services.common import get_project

from .test_phase3_backend import call

PLANNED_PROMPTS = {
    "kickoff_interview", "write_prd", "refine_backlog", "write_user_stories", "design_architecture",
    "write_adr", "design_data_model", "design_api", "implement_story", "code_review", "write_tests",
    "triage_defect", "security_review", "plan_release", "release_readiness_review", "incident_response",
    "write_postmortem", "client_handover", "deliver_project",
}  # fmt: skip


async def _read(c: Client, uri: str) -> str:
    res = await c.read_resource(uri)
    return str(res.contents[0].text)  # type: ignore[union-attr]


async def test_every_planned_prompt_exists_and_names_real_tools(app: App) -> None:
    async with Client(app.server) as c:
        prompts = {p.name: p for p in (await c.list_prompts()).prompts}
        assert set(prompts) >= PLANNED_PROMPTS, PLANNED_PROMPTS - set(prompts)
        tools = {t.name for t in (await c.list_tools()).tools}
        resources = {r.uri_template for r in (await c.list_resource_templates()).resource_templates}
        resources |= {str(r.uri) for r in (await c.list_resources()).resources}
        for name, prompt in prompts.items():
            args = {a.name: "x" for a in prompt.arguments or [] if a.required}
            args = {**args, **({"project": "shop"} if "project" in args else {})}
            text = (await c.get_prompt(name, args)).messages[0].content.text  # type: ignore[union-attr]
            # every `snake_case` name in a prompt is a tool, another prompt, or a field name
            for ref in re.findall(r"`([a-z]+_[a-z_]+)`", text):
                assert ref in tools or ref in prompts or ref in {"force"}, f"{name}: unknown `{ref}`"
            for uri in re.findall(r"sdlc://[\w/{}.-]+", text):
                generic = re.sub(r"/shop/", "/{slug}/", uri).replace("{project}", "{slug}")
                generic = re.sub(r"/environments/[a-z]+$", "/environments/{env}", generic)
                generic = re.sub(r"/releases/x$", "/releases/{version}", generic)
                generic = re.sub(r"^sdlc://standards/[\w-]+$", "sdlc://standards/{topic}", generic)
                assert generic in resources, f"{name}: unknown resource {uri}"


async def test_quality_environment_and_release_resources(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Shop"))["slug"]
        with app.db.session() as s:
            p = get_project(s, slug)
            s.add(TestRun(project_id=p.id, kind="backend", tool="pytest", ok=True, total=3, passed=3))
            findings.record_scan(
                s, p, category="sast", tool="bandit", target="backend", ok=False, summary={},
                findings=[{"rule": "B105", "severity": "high", "title": "Hard-coded password",
                           "file": "app/x.py", "line": 3, "category": "security"}],
            )  # fmt: skip
            s.commit()
        tests = json.loads(await _read(c, f"sdlc://projects/{slug}/tests/latest"))
        assert tests["kinds"]["backend"]["latest"]["passed"] == 3
        found = json.loads(await _read(c, f"sdlc://projects/{slug}/security/findings"))
        assert found["by_severity"] == {"high": 1} and found["findings"][0]["tool"] == "bandit"

        await call(c, "config_set", project=slug, env="staging", key="LOG_LEVEL", value="debug")
        await call(c, "secret_set", project=slug, env="staging", name="API_KEY", value="s3cret-value-1")
        env = await _read(c, f"sdlc://projects/{slug}/environments/staging")
        data = json.loads(env)
        assert data["config"]["values"]["LOG_LEVEL"] == "debug" and data["deployments"] == []
        assert [x["name"] for x in data["secrets"]] == ["API_KEY"] and "s3cret-value-1" not in env

        await call(c, "release_create", project=slug)
        rel = json.loads(await _read(c, f"sdlc://projects/{slug}/releases/0.1.0"))
        assert rel["version"] == "0.1.0" and rel["status"] == "draft" and "gate_results" in rel
        assert "no release 9.9.9" in str(await _error(c, f"sdlc://projects/{slug}/releases/9.9.9"))


async def _error(c: Client, uri: str) -> object:
    try:
        await c.read_resource(uri)
    except Exception as exc:  # the error text is what is checked
        return exc
    raise AssertionError(f"{uri} should fail")


async def test_templates_and_playbooks(app: App) -> None:
    async with Client(app.server) as c:
        idx = json.loads(await _read(c, "sdlc://templates"))
        assert {p["framework"] for p in idx["backend_packs"]} == {"fastapi", "django", "express"}
        assert {p["framework"] for p in idx["frontend_packs"]} == {"react", "nextjs"}
        assert "backend-fastapi" in idx["template_dirs"] and "fastapi-react-postgres" in idx["presets"]
        pack = json.loads(await _read(c, "sdlc://templates/backend-fastapi"))
        assert "app/core/config.py.j2" in pack["files"] and "name" in pack["variables"]
        assert "unknown template pack" in str(await _error(c, "sdlc://templates/rails"))

        books = json.loads(await _read(c, "sdlc://playbooks"))["playbooks"]
        assert books == ["hotfix", "incident", "new-feature", "new-project", "release"]
        assert "hotfix_start" in await _read(c, "sdlc://playbooks/hotfix")
        assert "unknown playbook" in str(await _error(c, "sdlc://playbooks/nope"))


def test_state_changing_tools_map_to_resources() -> None:
    assert notify.affected("deploy", {"project": "shop", "env": "staging"}) == [
        "sdlc://projects/shop/environments/staging",
        "sdlc://projects/shop/status",
    ]
    assert notify.affected("promote", {"project": "shop"})[:2] == [
        "sdlc://projects/shop/environments/staging",
        "sdlc://projects/shop/environments/prod",
    ]
    assert "sdlc://projects/shop/releases/1.0.0" in notify.affected(
        "release_publish", {"project": "shop", "version": "1.0.0"}
    )
    assert notify.affected("sast_scan", {"project": "shop"})[0] == "sdlc://projects/shop/security/findings"
    assert notify.affected("project_list", {}) == [] and notify.affected("deploy", {}) == []


async def test_listeners_receive_resource_updates(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Shop", init_git=False))["slug"]
        uri = f"sdlc://projects/{slug}/environments/staging"
        async with c.listen(resource_subscriptions=[uri]) as sub:
            await call(c, "config_set", project=slug, env="staging", key="LOG_LEVEL", value="info")
            with anyio.fail_after(5):
                event = await sub.__aiter__().__anext__()
        assert isinstance(event, ResourceUpdated) and event.uri == uri
