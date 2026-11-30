"""Phase 6: version control, containers and CI/CD."""

from __future__ import annotations

import os
import re
import shutil
import subprocess

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.redact import _PATTERNS
from sdlc_forge.services import cicd, containers
from sdlc_forge.services.security import _benign_url_creds

from .test_phase3_backend import _design, call, fails


def _docker_running() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


# ---- unit-level checks -------------------------------------------------------------------------


def test_dockerfile_rules() -> None:
    bad = (
        "FROM python\nENV API_KEY=abc\nADD https://x.example/a.tgz /a\n"
        'RUN curl -s https://x | sh\nCMD ["x"]\n'
    )
    rules = {i["rule"] for i in containers.lint_dockerfile(bad, "Dockerfile")}
    assert {
        "docker:unpinned-base",
        "docker:secret-in-image",
        "docker:add-url",
        "docker:curl-pipe-sh",
        "docker:runs-as-root",
        "docker:no-healthcheck",
    } <= rules
    good = "FROM python:3.12-slim AS b\nFROM python:3.12-slim\nUSER app\nHEALTHCHECK CMD true\n"
    assert containers.lint_dockerfile(good, "Dockerfile") == []
    nginx = "FROM nginxinc/nginx-unprivileged:1.27-alpine\nHEALTHCHECK CMD true\n"
    assert containers.lint_dockerfile(nginx, "Dockerfile") == []


def test_url_credentials_in_secret_scan() -> None:
    url_pat = next(p for p in _PATTERNS if "://" in p.pattern)
    assert _benign_url_creds(url_pat, "DATABASE_URL: postgresql://${USER}:${POSTGRES_PASSWORD}@db/x")
    assert _benign_url_creds(url_pat, "TEST_DATABASE_URL: postgresql://ci:ci@localhost/ci")
    assert not _benign_url_creds(url_pat, "DATABASE_URL=postgresql://app:Sup3r-Secret-99@prod-db/app")


def test_pipeline_validators() -> None:
    broken = {
        True: {"push": None},  # how PyYAML reads a bare `on:` key
        "jobs": {
            "build": {"steps": [{"uses": "actions/checkout"}, {"run": "x", "uses": "a/b@v1"}]},
            "deploy": {
                "runs-on": "ubuntu-latest",
                "needs": ["nope"],
                "steps": [{"uses": "some/action@main"}],
            },
        },
    }
    msgs = [i["message"] for i in cicd._validate_github(broken)]
    assert any("missing runs-on" in m for m in msgs)
    assert any("not pinned" in m for m in msgs)
    assert any("exactly one of 'uses' or 'run'" in m for m in msgs)
    assert any("needs unknown job 'nope'" in m for m in msgs)
    assert any("moving branch" in m for m in msgs)
    assert any("permissions" in m for m in msgs)
    gl = {
        "stages": ["test"],
        "a": {"stage": "build", "script": ["x"]},
        "b": {"stage": "test", "needs": ["zz"]},
    }
    gl_msgs = [i["message"] for i in cicd._validate_gitlab(gl)]
    assert (
        "unknown stage 'build'" in gl_msgs
        and "missing script" in gl_msgs
        and "needs unknown job 'zz'" in gl_msgs
    )


# ---- version control -------------------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
async def test_git_workflow(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Vcs Demo", init_git=False))["slug"]
        root = app.workspace.project_dir(slug)
        assert "git_init" in await fails(c, "git_status", project=slug)
        init = await call(c, "git_init", project=slug)
        assert init["initialized"] and init["branch"] == "main" and init["commits"] == 0
        assert "email" in await fails(c, "git_identity_set", project=slug, name="X", email="not-an-email")
        ident = await call(
            c, "git_identity_set", project=slug, name="Forge Test", email="forge-test@example.com"
        )
        assert ident["identity"]["scope"] == "repository"

        assert "Conventional Commits" in await fails(c, "commit", project=slug, message="initial")
        first = await call(c, "commit", project=slug, message="chore: initial project files")
        assert first["author"] == "Forge Test <forge-test@example.com>" and first["files"] >= 4

        task = await call(c, "task_create", project=slug, title="Add order export")
        br = await call(c, "branch_create", project=slug, key=task["key"])
        assert br["branch"] == "feature/TASK-001-add-order-export"
        t = await call(c, "task_list", project=slug)
        moved = t["columns"]["in_progress"][0]
        assert moved["key"] == "TASK-001" and moved["branch"] == br["branch"]

        (root / "export.py").write_text("print('export')\n", encoding="utf-8")
        second = await call(c, "commit", project=slug, message="feat(orders): add CSV export")
        assert second["message"].endswith("Refs: TASK-001") and second["branch"] == br["branch"]

        (root / "client.py").write_text('API_KEY = "sk-live_abcdefghijklmnopqrstuvwx"\n', encoding="utf-8")
        assert "possible secrets" in await fails(c, "commit", project=slug, message="feat: add client")
        assert (await call(c, "git_diff", project=slug, staged=True))["patch"] == ""  # unstaged again

        log = await call(c, "git_log", project=slug)
        assert [entry["type"] for entry in log] == ["feat", "chore"]
        assert "credentials" in await fails(
            c, "remote_add", project=slug, url="https://user:pw@github.com/acme/x.git"
        )
        await call(c, "remote_add", project=slug, url="https://github.com/acme/vcs-demo.git")
        gate = await call(c, "git_push", project=slug)
        assert gate["status"] == "confirmation_required" and "github.com/acme/vcs-demo.git" in gate["summary"]
        owners = await call(c, "codeowners_generate", project=slug, owners={"backend/": ["@acme/api"]})
        assert owners["rules"] == 1 and "@acme/api" in (root / ".github/CODEOWNERS").read_text(
            encoding="utf-8"
        )
        assert "owners must be" in await fails(c, "codeowners_generate", project=slug, owners={"x/": ["bob"]})
        prot = await call(c, "branch_protection_recommendations", project=slug)
        assert prot["settings"]["allow_force_pushes"] is False


# ---- containers and CI -----------------------------------------------------------------------------


async def test_containers_and_pipelines(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        assert "backend_scaffold" in await fails(c, "compose_generate", project=slug)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        await call(c, "frontend_scaffold", project=slug)
        root = app.workspace.project_dir(slug)

        check = await call(c, "dockerfile_check", project=slug)
        assert check["backend"]["issues"] == [] and check["frontend"]["issues"] == []

        out = await call(c, "compose_generate", project=slug)
        assert out["services"] == ["db", "migrate", "backend", "frontend"]
        compose = yaml.safe_load((root / "deploy/compose.yaml").read_text(encoding="utf-8"))
        backend = compose["services"]["backend"]
        assert backend["read_only"] and backend["cap_drop"] == ["ALL"]
        assert backend["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
        assert "ports" not in compose["services"]["db"]
        assert (root / "deploy/.gitignore").read_text(encoding="utf-8").strip().endswith("env/*.env")
        example = (root / "deploy/env/prod.env.example").read_text(encoding="utf-8")
        assert "SECRET_KEY=\n" in example and "COMPOSE_PROJECT_NAME=bakery-prod" in example
        if shutil.which("docker"):
            v = await call(c, "compose_validate", project=slug, env="prod")
            assert v["ok"] and v["services"] == ["backend", "db", "frontend", "migrate"]

        helm = await call(c, "k8s_manifests_generate", project=slug, host="shop.example.com")
        chart = root / helm["chart"]
        assert yaml.safe_load((chart / "Chart.yaml").read_text(encoding="utf-8"))["appVersion"] == "0.1.0"
        values = yaml.safe_load((chart / "values.yaml").read_text(encoding="utf-8"))
        assert (
            values["ingress"]["host"] == "shop.example.com" and values["existingSecret"] == "bakery-secrets"
        )
        backend_tpl = (chart / "templates/backend.yaml").read_text(encoding="utf-8")
        assert "runAsNonRoot: true" in backend_tpl and "readOnlyRootFilesystem: true" in backend_tpl
        assert "path: /readyz" in backend_tpl and "COMP" not in backend_tpl
        assert "DNS name" in await fails(c, "k8s_manifests_generate", project=slug, host="bad host!")

        gh = await call(c, "ci_generate", project=slug)
        assert gh["jobs"] == [
            "backend",
            "frontend",
            "e2e",
            "security",
            "images",
            "deploy-staging",
            "deploy-prod",
        ]
        text = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        assert re.search(r"^on:\n", text, re.M) and "--cov-fail-under=80" in text and "environment:" in text
        await call(c, "ci_generate", project=slug, provider="gitlab")
        val = await call(c, "ci_validate", project=slug)
        assert val["ok"], val
        assert set(val["files"]) == {".github/workflows/ci.yml", ".gitlab-ci.yml"}

        strat = await call(c, "cd_strategy_set", project=slug, env="prod", strategy="blue-green")
        assert "switches traffic" in strat["meaning"]
        env = (await call(c, "project_get", project=slug))["environments"]
        assert next(e for e in env if e["name"] == "prod")["config"]["deploy_strategy"] == "blue-green"

        if not _docker_running():
            assert "Docker Engine is not running" in await fails(
                c, "image_build", project=slug, component="backend"
            )
        assert await call(c, "build_list", project=slug) == []
        local = await call(c, "ci_run_local", project=slug, stages=["dockerfile"])
        assert local["ok"] and local["stages"][0]["stage"] == "dockerfile"
        assert "Input should be" in await fails(c, "ci_run_local", project=slug, stages=["deploy"])


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") and _docker_running()),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_image_build_records_artifact(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        b = await call(c, "image_build", project=slug, component="backend", version="0.1.0")
        assert b["ok"] and b["image"] == f"local/{slug}-backend:0.1.0" and b["image_id"].startswith("sha256:")
        assert b["labels"]["org.opencontainers.image.version"] == "0.1.0"
        assert (await call(c, "build_list", project=slug))[0]["id"] == b["id"]
        gate = await call(c, "image_push", project=slug, build_id=b["id"])
        assert gate["status"] == "confirmation_required"
        assert "rebuild with registry" in await fails(
            c, "image_push", project=slug, build_id=b["id"], confirm_token=gate["confirm_token"]
        )
