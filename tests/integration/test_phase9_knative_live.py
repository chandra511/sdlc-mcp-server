"""Live Knative test (slow): Docker Desktop's Kubernetes with Knative Serving + Kourier.

With ``SDLC_SLOW_TESTS=1``, a running Docker engine and the ``docker-desktop`` kubectl context, this builds
the Bakery
sample, installs Knative Serving and Kourier from their release manifests (idempotent; left installed),
deploys version 0.1.0 as Knative Services, runs the smoke test through the Kourier gateway, deploys a broken
0.1.1 and checks the automatic rollback is a traffic switch back to the 0.1.0 revisions, then backs the
database up and restores it.

``SDLC_KNATIVE_KEEP=1`` leaves the sample deployed (services scale to zero when idle; the database is stopped)
instead of deleting its namespace.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess

import pytest
from mcp import Client

from sdlc_forge.app import App

from .test_phase3_backend import _design, call
from .test_phase6_delivery import _docker_running


def _desktop_context() -> bool:
    if shutil.which("kubectl") is None:
        return False
    res = subprocess.run(
        ["kubectl", "config", "get-contexts", "-o", "name"], capture_output=True, text=True, check=False
    )
    return "docker-desktop" in res.stdout.split()


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") == "1" and _docker_running() and _desktop_context()),
    reason="needs SDLC_SLOW_TESTS=1, a running Docker engine and the docker-desktop kubectl context",
)
async def test_knative_deploy_rollback_backup_restore(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "backend_add_auth", project=slug)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]
        await call(c, "compose_generate", project=slug)
        await call(c, "env_create", project=slug, name="kn", provider="knative")
        await call(c, "secrets_bootstrap", project=slug, env="kn")
        gate = await call(c, "env_knative_configure", project=slug, env="kn", public_port=8195, install=True)
        assert gate["status"] == "confirmation_required" and "Knative Serving" in gate["summary"]
        conf = await call(
            c,
            "env_knative_configure",
            project=slug,
            env="kn",
            public_port=8195,
            install=True,
            confirm_token=gate["confirm_token"],
        )
        assert conf["install"]["ok"], conf
        assert conf["check"]["url"] == f"http://frontend.{slug}-kn.127.0.0.1.sslip.io:8195", conf
        keep = os.environ.get("SDLC_KNATIVE_KEEP") == "1"
        try:
            first = await call(c, "deploy", project=slug, env="kn", version="0.1.0")
            assert first["ok"], first
            start = next(st for st in first["deployment"]["steps"] if st["step"] == "start")
            assert set(start["revisions"]) == {"backend", "frontend"}
            good = start["revisions"]
            assert all(r.startswith(f"{comp}-v0-1-0-") for comp, r in good.items())
            assert start["traffic"]["backend"]["traffic"] == {good["backend"]: 100}
            assert any(st["step"] == "smoke" and st["ok"] for st in first["deployment"]["steps"])

            svc = app.workspace.project_dir(slug) / "backend/app/services/product.py"
            svc.write_text(
                svc.read_text(encoding="utf-8") + "\nraise RuntimeError('broken on purpose')\n",
                encoding="utf-8",
            )
            broken = await call(c, "deploy", project=slug, env="kn", version="0.1.1")
            assert not broken["ok"] and broken["deployment"]["status"] == "rolled_back", broken
            assert broken["rollback"]["to_version"] == "0.1.0" and broken["rollback"]["healthy"], broken
            history = await call(c, "deploy_history", project=slug, env="kn")
            rollback = next(d for d in history if d.get("rollback_of"))
            assert rollback["status"] == "healthy"
            health = await call(c, "env_health", project=slug, env="kn")
            assert health["healthy"], json.dumps(health, indent=1, default=str)[-5000:]

            backup = await call(c, "db_backup_env", project=slug, env="kn")
            assert backup["bytes"] > 0, backup
            gate = await call(c, "db_restore_env", project=slug, env="kn", backup=backup["file"])
            restored = await call(
                c,
                "db_restore_env",
                project=slug,
                env="kn",
                backup=backup["file"],
                confirm_token=gate["confirm_token"],
            )
            assert restored["ok"], restored
            assert (await call(c, "env_health", project=slug, env="kn"))["healthy"]
        finally:
            if keep:
                subprocess.run(
                    [
                        "kubectl",
                        "--context",
                        "docker-desktop",
                        "-n",
                        f"{slug}-kn",
                        "scale",
                        "statefulset/db",
                        "--replicas=0",
                    ],
                    capture_output=True,
                    check=False,
                )
            else:
                g = await call(c, "env_down", project=slug, env="kn", remove_volumes=True)
                await call(
                    c,
                    "env_down",
                    project=slug,
                    env="kn",
                    remove_volumes=True,
                    confirm_token=g["confirm_token"],
                )
