"""Phase 7: environments and secrets, deployments with rollback, releases.

The fast tests cover secrets, configuration, versioning, changelogs and the release gate. With
SDLC_SLOW_TESTS=1 and a running Docker engine, ``test_deploy_release_and_rollback`` builds the images,
deploys to staging, cuts and approves a release, publishes it to prod, then deploys a broken version and
checks that it rolls back (several minutes).
"""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.vault import Vault
from sdlc_forge.services import release as rel

from .test_phase3_backend import _design, call, fails
from .test_phase6_delivery import _docker_running


def test_vault_roundtrip_and_key_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SDLC_MASTER_KEY", raising=False)
    v = Vault(tmp_path)
    token = v.encrypt("hunter2-secret")
    assert token != "hunter2-secret" and v.decrypt(token) == "hunter2-secret"
    assert (tmp_path / "master.key").is_file()
    assert Vault(tmp_path).decrypt(token) == "hunter2-secret"  # same key file
    other = Vault(tmp_path / "elsewhere")
    with pytest.raises(SDLCError, match="master key"):
        other.decrypt(token)
    g = Vault.generate(40)
    assert len(g) == 40 and g.isalnum()


def test_semver_helpers() -> None:
    assert rel.bump("1.2.3", "patch") == "1.2.4"
    assert rel.bump("1.2.3", "minor") == "1.3.0"
    assert rel.bump("1.2.3", "major") == "2.0.0"
    with pytest.raises(SDLCError):
        rel.parse("1.2")


async def test_environment_config_and_secrets(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Ops Demo", init_git=False))["slug"]
        assert "secret_set" in await fails(
            c, "config_set", project=slug, env="staging", key="DB_PASSWORD", value="x"
        )
        await call(c, "config_set", project=slug, env="staging", key="LOG_LEVEL", value="DEBUG")
        await call(c, "feature_flag_set", project=slug, env="staging", flag="new_checkout", enabled=True)
        value = "pk_test_" + "a1b2c3" * 6
        out = await call(c, "secret_set", project=slug, env="staging", name="PAYMENT_KEY", value=value)
        assert out["fingerprint"] and value not in json.dumps(out)
        boot = await call(c, "secrets_bootstrap", project=slug, env="staging")
        assert boot["generated"] == ["POSTGRES_PASSWORD", "SECRET_KEY"]
        assert (await call(c, "secrets_bootstrap", project=slug, env="staging"))["generated"] == []
        listing = await call(c, "secret_list", project=slug, env="staging")
        assert [x["name"] for x in listing] == ["PAYMENT_KEY", "POSTGRES_PASSWORD", "SECRET_KEY"]
        assert value not in json.dumps(listing)
        audit = (await c.call_tool("audit_query", {"tool": "secret_set"})).structured_content
        assert value not in json.dumps(audit)

        await call(c, "secrets_bootstrap", project=slug, env="prod")
        diff = await call(c, "config_diff", project=slug)
        assert diff["config"]["only_in_staging"] == ["LOG_LEVEL"] and diff["secrets"]["same_value"] == []

        gate = await call(c, "secret_rotate", project=slug, env="staging", name="SECRET_KEY")
        assert gate["status"] == "confirmation_required"
        before = {x["name"]: x["fingerprint"] for x in listing}
        await call(
            c,
            "secret_rotate",
            project=slug,
            env="staging",
            name="SECRET_KEY",
            confirm_token=gate["confirm_token"],
        )
        after = {
            x["name"]: x["fingerprint"] for x in await call(c, "secret_list", project=slug, env="staging")
        }
        assert after["SECRET_KEY"] != before["SECRET_KEY"] and after["PAYMENT_KEY"] == before["PAYMENT_KEY"]

        qa = await call(c, "env_create", project=slug, name="qa", promotion_order=1)
        assert qa["provider"] == "compose" and qa["secrets"] == []
        assert "already exists" in await fails(c, "env_create", project=slug, name="qa")


async def test_env_rendering_and_deploy_guards(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        await call(c, "compose_generate", project=slug)
        assert "secrets_bootstrap" in await fails(c, "env_up", project=slug, env="staging")
        assert "backend/.env" in await fails(c, "env_up", project=slug, env="dev")
        # Protected environments need an approved release before a deploy.
        assert "must be approved" in await fails(c, "deploy", project=slug, env="prod")
        assert "nothing healthy" in await fails(c, "promote", project=slug)

        from sdlc_forge.services import environments as envs
        from sdlc_forge.services.common import get_project

        await call(c, "secrets_bootstrap", project=slug, env="staging")
        await call(c, "feature_flag_set", project=slug, env="staging", flag="beta", enabled=False)
        with app.db.session() as s:
            out = envs.render(s, app.vault, app.workspace, get_project(s, slug), "staging", image_tag="9.9.9")
        text = (app.workspace.project_dir(slug) / out["file"].split("/", 1)[1]).read_text(encoding="utf-8")
        assert "IMAGE_TAG=9.9.9" in text and "FEATURE_BETA=false" in text and "SECRET_KEY=" in text
        assert "COMPOSE_PROJECT_NAME=bakery-staging" in text and "never commit" in text


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
async def test_versioning_and_changelog(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Rel Demo"))["slug"]
        root = app.workspace.project_dir(slug)
        await call(c, "git_identity_set", project=slug, name="Forge Test", email="forge-test@example.com")
        await call(c, "commit", project=slug, message="chore: initial files")
        import subprocess

        subprocess.run(
            ["git", "tag", "-a", "v0.1.0", "-m", "first"], cwd=root, check=True, capture_output=True
        )
        (root / "a.txt").write_text("a", encoding="utf-8")
        await call(c, "commit", project=slug, message="feat(orders): export orders as CSV")
        (root / "b.txt").write_text("b", encoding="utf-8")
        await call(c, "commit", project=slug, message="fix: totals rounding")
        bumped = await call(c, "version_bump", project=slug)
        assert (bumped["from"], bumped["to"], bumped["last_tag"]) == ("0.1.0", "0.2.0", "v0.1.0")
        assert (root / "VERSION").read_text(encoding="utf-8").strip() == "0.2.0"
        bug = await call(c, "defect_create", project=slug, title="Login loops", severity="S2")
        await call(c, "defect_update", project=slug, key=bug["key"], status="fixed", fixed_in_version="0.2.0")
        created = await call(c, "release_create", project=slug)
        assert created["version"] == "0.2.0" and created["status"] == "draft"
        cl = (root / "CHANGELOG.md").read_text(encoding="utf-8")
        assert "## [0.2.0]" in cl and "### Added\n- export orders as CSV (orders)" in cl
        assert "- totals rounding" in cl and "Login loops (BUG-001)" in cl
        assert cl.index("## [Unreleased]") < cl.index("## [0.2.0]")
        await call(c, "release_create", project=slug)  # idempotent: one section, not two
        assert (root / "CHANGELOG.md").read_text(encoding="utf-8").count("## [0.2.0]") == 1
        assert "candidate" in await fails(c, "release_approve", project=slug, approver="Dana")
        assert "approved first" in await fails(
            c,
            "release_publish",
            project=slug,
            confirm_token=(await call(c, "release_publish", project=slug))["confirm_token"],
        )
        (root / "c.txt").write_text("c", encoding="utf-8")
        await call(c, "commit", project=slug, message="feat!: new pricing model")
        assert (await call(c, "version_bump", project=slug))["to"] == "1.0.0"


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") and _docker_running()),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_deploy_release_and_rollback(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]
        await call(c, "compose_generate", project=slug)
        for env, port in (("staging", "18081"), ("prod", "18082")):
            await call(c, "config_set", project=slug, env=env, key="PUBLIC_PORT", value=port)
            await call(c, "secrets_bootstrap", project=slug, env=env)
            # Start clean: a volume left by an earlier project with the same name has another password.
            g = await call(c, "env_down", project=slug, env=env, remove_volumes=True)
            await call(
                c, "env_down", project=slug, env=env, remove_volumes=True, confirm_token=g["confirm_token"]
            )
        try:
            staging = await call(c, "deploy", project=slug, env="staging")
            assert staging["ok"], staging
            assert staging["url"] == "http://127.0.0.1:18081"
            await call(c, "release_create", project=slug)
            rc = await call(c, "release_candidate", project=slug)
            assert rc["release"]["status"] == "candidate"
            await call(c, "release_approve", project=slug, approver="Test client (automated test)")
            gate = await call(c, "release_publish", project=slug)
            pub = await call(c, "release_publish", project=slug, confirm_token=gate["confirm_token"])
            assert pub["ok"] and pub["release"]["status"] == "released", pub
            hist = await call(c, "deploy_history", project=slug, env="prod")
            st = await call(c, "deploy_history", project=slug, env="staging")
            assert hist[0]["images"]["backend"]["image_id"] == st[0]["images"]["backend"]["image_id"]
            files = pub["release"]["artifacts"]["files"]
            assert {"SHA256SUMS", "images.json", "notes-client.md", "CHANGELOG.md"} <= set(files)

            svc = app.workspace.project_dir(slug) / "backend/app/services/product.py"
            svc.write_text(
                svc.read_text(encoding="utf-8") + "\nraise RuntimeError('broken on purpose')\n",
                encoding="utf-8",
            )
            broken = await call(c, "deploy", project=slug, env="staging", version="0.1.1")
            assert not broken["ok"] and broken["deployment"]["status"] == "rolled_back"
            assert broken["rollback"]["to_version"] == "0.1.0" and broken["rollback"]["healthy"]
            health = await call(c, "env_health", project=slug, env="staging")
            assert health["healthy"] and all(
                x["image"].endswith(":0.1.0")
                for x in health["services"]
                if x["service"] in ("backend", "frontend")
            )
            backup = await call(c, "db_backup_env", project=slug, env="staging")
            assert backup["bytes"] > 0
        finally:
            for env in ("staging", "prod"):
                g = await call(c, "env_down", project=slug, env=env, remove_volumes=True)
                if g.get("status") == "confirmation_required":
                    await call(
                        c,
                        "env_down",
                        project=slug,
                        env=env,
                        remove_volumes=True,
                        confirm_token=g["confirm_token"],
                    )
