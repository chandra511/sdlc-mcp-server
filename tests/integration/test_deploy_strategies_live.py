"""Live tests for deploy strategies, off-site backups and uptime probes (SDLC_SLOW_TESTS=1, Docker running).

* ``test_bluegreen_compose_rolls_back_a_broken_build``: blue-green on compose: deploy, switch to a new color,
  a broken build never takes traffic, an explicit rollback is an instant switch.
* ``test_k8s_bluegreen_canary_and_helm``: on the docker-desktop Kubernetes context: blue-green switch,
  canary promoted after analysis, a broken canary aborted with stable untouched, and (when helm is on PATH)
  the same app installed with the Helm chart and rolled back with ``helm rollback``.
* ``test_minio_offsite_backup_and_dr_drill``: managed MinIO, a dump copied off-site, the local copy deleted,
  ``dr_drill source="offsite"`` restores it.
* ``test_blackbox_probe_fires_for_a_down_env``: the observability stack probes an environment that does not
  answer and ``UptimeProbeFailed`` fires.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import offsite, ops
from sdlc_forge.services.common import get_project

from .test_phase3_backend import _design, call
from .test_phase6_delivery import _docker_running

SLOW = os.environ.get("SDLC_SLOW_TESTS") == "1"
needs_docker = pytest.mark.skipif(
    not (SLOW and _docker_running()), reason="needs SDLC_SLOW_TESTS=1 and Docker"
)


def _k8s_ready() -> bool:
    if shutil.which("kubectl") is None:
        return False
    res = subprocess.run(
        ["kubectl", "--context", "docker-desktop", "get", "--raw", "/readyz"], capture_output=True, timeout=30
    )
    return res.returncode == 0


async def _app_project(c: Client) -> str:
    slug = await _design(c)
    await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
    await call(c, "backend_add_auth", project=slug)
    assert (await call(c, "backend_install", project=slug))["ok"]
    assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
    await call(c, "frontend_scaffold", project=slug)
    assert (await call(c, "frontend_install", project=slug))["ok"]
    return str(slug)


def _why(result: dict[str, Any]) -> str:
    """The deployment's steps without log tails, as JSON text for assertion messages (a text message is
    printed whole, a dict is cut short)."""
    steps = (result.get("deployment") or {}).get("steps") or []
    brief = [{k: v for k, v in st.items() if k not in ("logs", "log")} for st in steps] or [result]
    return json.dumps(brief, indent=1, default=str)[-6000:]


def _get(url: str) -> tuple[int, dict[str, str]]:
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return r.status, dict(r.headers)
    except OSError:
        return 0, {}


def _break(app: App, slug: str) -> None:
    svc = app.workspace.project_dir(slug) / "backend/app/services/product.py"
    svc.write_text(
        svc.read_text(encoding="utf-8") + "\nraise RuntimeError('broken on purpose')\n", encoding="utf-8"
    )


def _touch(app: App, slug: str, n: int) -> None:
    """A harmless source change, so each version is a new build."""
    f = app.workspace.project_dir(slug) / "backend/app/__init__.py"
    f.write_text(f.read_text(encoding="utf-8") + f"\n# build {n}\n", encoding="utf-8")


async def _down(c: Client, slug: str, env: str) -> None:
    g = await call(c, "env_down", project=slug, env=env, remove_volumes=True)
    if g.get("status") == "confirmation_required":
        await call(
            c, "env_down", project=slug, env=env, remove_volumes=True, confirm_token=g["confirm_token"]
        )


@needs_docker
async def test_bluegreen_compose_rolls_back_a_broken_build(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _app_project(c)
        await call(c, "compose_generate", project=slug)
        await call(c, "config_set", project=slug, env="staging", key="PUBLIC_PORT", value="18181")
        await call(c, "secrets_bootstrap", project=slug, env="staging")
        await call(c, "cd_strategy_set", project=slug, env="staging", strategy="blue-green")
        await _down(c, slug, "staging")
        try:
            first = await call(c, "deploy", project=slug, env="staging")
            assert first["ok"], _why(first)
            assert first["deployment"]["strategy"] == "blue-green"
            assert _get("http://127.0.0.1:18181/healthz")[1].get("X-Deploy-Color") == "blue"

            _touch(app, slug, 1)
            second = await call(c, "deploy", project=slug, env="staging", version="0.1.1")
            assert second["ok"], _why(second)
            start = next(st for st in second["deployment"]["steps"] if st["step"] == "start")
            assert start["bluegreen"]["live"] == "green" and start["bluegreen"]["kept_for_rollback"] == "blue"
            assert _get("http://127.0.0.1:18181/healthz")[1].get("X-Deploy-Color") == "green"
            health = await call(c, "env_health", project=slug, env="staging")
            running = {x["service"] for x in health["services"] if x["state"] == "running"}
            assert {"backend_blue", "backend_green", "edge"} <= running  # the old color stays up

            _break(app, slug)
            broken = await call(c, "deploy", project=slug, env="staging", version="0.1.2")
            assert not broken["ok"] and broken["deployment"]["status"] == "rolled_back", broken
            assert broken["rollback"]["to_version"] == "0.1.1" and broken["rollback"]["healthy"]
            # the broken color never took traffic: green kept serving the whole time
            code, headers = _get("http://127.0.0.1:18181/healthz")
            assert code == 200 and headers.get("X-Deploy-Color") == "green"

            gate = await call(c, "rollback", project=slug, env="staging", to_version="0.1.0")
            back = await call(
                c,
                "rollback",
                project=slug,
                env="staging",
                to_version="0.1.0",
                confirm_token=gate["confirm_token"],
            )
            assert back["ok"], _why(back)
            start = next(st for st in back["deployment"]["steps"] if st["step"] == "start")
            assert start["bluegreen"]["switched"] == "green -> blue"  # instant: blue still ran 0.1.0
            assert _get("http://127.0.0.1:18181/healthz")[1].get("X-Deploy-Color") == "blue"
        finally:
            await _down(c, slug, "staging")


@pytest.mark.skipif(
    not (SLOW and _docker_running() and _k8s_ready()),
    reason="needs SDLC_SLOW_TESTS=1 and docker-desktop Kubernetes",
)
async def test_k8s_bluegreen_canary_and_helm(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _app_project(c)
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "secrets_bootstrap", project=slug, env="kube")
        cfg = await call(
            c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", public_port=18195
        )
        assert cfg["check"].get("server"), cfg
        url = "http://127.0.0.1:18195"
        try:
            # ---- blue-green ----
            await call(c, "cd_strategy_set", project=slug, env="kube", strategy="blue-green")
            first = await call(c, "deploy", project=slug, env="kube")
            assert first["ok"], _why(first)
            _touch(app, slug, 1)
            second = await call(c, "deploy", project=slug, env="kube", version="0.1.1")
            assert second["ok"], _why(second)
            start = next(st for st in second["deployment"]["steps"] if st["step"] == "start")
            assert start["bluegreen"]["switched"] == "blue -> green" and _get(url + "/healthz")[0] == 200

            # ---- canary ----
            await call(c, "cd_strategy_set", project=slug, env="kube", strategy="canary", canary_weight=50)
            stable = await call(c, "deploy", project=slug, env="kube", version="0.1.1")
            assert stable["ok"], stable  # first canary deploy: becomes the stable track
            _touch(app, slug, 2)
            promoted = await call(c, "deploy", project=slug, env="kube", version="0.1.2")
            assert promoted["ok"], promoted
            step = next(st for st in promoted["deployment"]["steps"] if st["step"] == "promote")
            assert step["promoted"] == "0.1.2" and step["analysis"]["requests"] > 0
            assert step["analysis"]["error_ratio"] <= 0.05
            _break(app, slug)
            aborted = await call(c, "deploy", project=slug, env="kube", version="0.1.3")
            assert not aborted["ok"] and aborted["deployment"]["status"] == "rolled_back", aborted
            assert aborted["rollback"]["healthy"] and _get(url + "/healthz")[0] == 200
            pods = subprocess.run(
                [
                    "kubectl",
                    "--context",
                    "docker-desktop",
                    "-n",
                    f"{slug}-kube",
                    "get",
                    "deploy",
                    "-o",
                    "name",
                ],
                capture_output=True,
                text=True,
            ).stdout
            assert "backend-canary" not in pods and "backend-stable" in pods

            # ---- Helm ----
            if shutil.which("helm") is None:
                pytest.skip("blue-green and canary verified; helm is not installed for the Helm part")
            await call(
                c,
                "env_k8s_configure",
                project=slug,
                env="kube",
                context="docker-desktop",
                public_port=18195,
                renderer="helm",
            )
            svc = app.workspace.project_dir(slug) / "backend/app/services/product.py"
            svc.write_text(
                svc.read_text(encoding="utf-8").replace("\nraise RuntimeError('broken on purpose')\n", "\n"),
                encoding="utf-8",
            )
            _touch(app, slug, 3)
            helm1 = await call(c, "deploy", project=slug, env="kube", version="0.1.4")
            assert helm1["ok"], helm1
            _touch(app, slug, 4)
            helm2 = await call(c, "deploy", project=slug, env="kube", version="0.1.5")
            assert helm2["ok"], helm2
            gate = await call(c, "rollback", project=slug, env="kube", to_version="0.1.4")
            back = await call(
                c,
                "rollback",
                project=slug,
                env="kube",
                to_version="0.1.4",
                confirm_token=gate["confirm_token"],
            )
            assert back["ok"], _why(back)
            hist = subprocess.run(
                [
                    "helm",
                    "history",
                    slug,
                    "--kube-context",
                    "docker-desktop",
                    "-n",
                    f"{slug}-kube",
                    "-o",
                    "json",
                ],
                capture_output=True,
                text=True,
            )
            assert len(json.loads(hist.stdout)) >= 3
        finally:
            await _down(c, slug, "kube")
            subprocess.run(
                [
                    "kubectl",
                    "--context",
                    "docker-desktop",
                    "delete",
                    "namespace",
                    f"{slug}-kube",
                    "--ignore-not-found",
                    "--wait=false",
                ],
                capture_output=True,
            )


@needs_docker
async def test_minio_offsite_backup_and_dr_drill(app: App) -> None:
    # the test's data directory is new each run, so it needs a managed server of its own: one already
    # there belongs to another data directory (other root credentials) and is left alone
    if subprocess.run(["docker", "inspect", offsite.MINIO_NAME], capture_output=True).returncode == 0:
        pytest.skip(f"a {offsite.MINIO_NAME} container already exists (started by another data directory)")
    try:
        async with Client(app.server, read_timeout_seconds=1200) as c:
            slug = (await call(c, "project_create", name="Offsite Drill", init_git=False))["slug"]
            user = slug.replace("-", "_")
            backups = app.workspace.project_dir(slug) / ".sdlc" / "backups"
            backups.mkdir(parents=True)
            dump = backups / "prod-20261201-000000.dump"
            _make_dump(user, dump)
            conf = await call(c, "offsite_configure", project=slug, env="prod", keep_days=30)
            assert conf["reachable"], conf
            assert conf["offsite"]["managed"] and conf["console"].startswith("http://127.0.0.1:")
            pushed = await call(c, "offsite_push", project=slug, env="prod")
            assert pushed["ok"] and pushed["object"].endswith("/prod/prod-20261201-000000.dump"), pushed
            listed = await call(c, "offsite_list", project=slug, env="prod")
            assert [b["name"] for b in listed["backups"]] == ["prod-20261201-000000.dump"]
            dump.unlink()  # the disaster: this machine's copies are gone
            out = await call(c, "dr_drill", project=slug, env="prod", source="offsite")
            assert out["ok"], out
            assert (
                out["source"] == "offsite"
                and out["tables"]["items"] == 25
                and out["alembic_version"] == "abc123"
            )
            assert out["backup"].endswith("offsite/prod-20261201-000000.dump")
            with app.db.session() as s:
                assert ops.load(app.workspace, get_project(s, slug))["dr_drills"][-1]["source"] == "offsite"
    finally:  # the server this test started, and its volume
        subprocess.run(["docker", "rm", "-f", offsite.MINIO_NAME], capture_output=True)
        subprocess.run(["docker", "volume", "rm", offsite.MINIO_VOLUME], capture_output=True)


def _make_dump(user: str, dest: Path) -> None:
    name = f"sdlc-forge-test-offsite-{int(time.time())}"
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "-e",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                "-e",
                f"POSTGRES_USER={user}",
                "-e",
                f"POSTGRES_DB={user}",
                ops.POSTGRES_IMAGE,
            ],
            check=True,
            capture_output=True,
        )
        for _ in range(60):
            if (
                subprocess.run(
                    ["docker", "exec", name, "pg_isready", "-h", "127.0.0.1", "-U", user], capture_output=True
                ).returncode
                == 0
            ):
                break
            time.sleep(1)
        sql = (
            "create table alembic_version (version_num varchar(32) primary key);"
            "insert into alembic_version values ('abc123');"
            "create table items (id serial primary key, label text);"
            "insert into items (label) select 'x' || g from generate_series(1, 25) g;"
        )
        subprocess.run(
            ["docker", "exec", name, "psql", "-U", user, "-d", user, "-c", sql],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["docker", "exec", name, "pg_dump", "-U", user, "-d", user, "-Fc", "-f", "/tmp/x.dump"],
            check=True,
            capture_output=True,
        )
        subprocess.run(["docker", "cp", f"{name}:/tmp/x.dump", str(dest)], check=True, capture_output=True)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


@needs_docker
async def test_blackbox_probe_fires_for_a_down_env(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=900) as c:
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        (root / "backend/app/core").mkdir(parents=True, exist_ok=True)
        (root / "backend/app/core/metrics.py").write_text("# stub\n", encoding="utf-8")
        # staging is "deployed" on a port where nothing answers
        await call(c, "config_set", project=slug, env="staging", key="PUBLIC_PORT", value="18999")
        await call(c, "secrets_bootstrap", project=slug, env="staging")
        out = await call(c, "observability_setup", project=slug, env="staging")
        assert "staging" in out["uptime_probes"]
        network = f"{slug}-staging_internal"  # the app's network, which the stack joins
        subprocess.run(["docker", "network", "create", network], capture_output=True)
        try:
            up = await call(c, "observability_up", project=slug, env="staging")
            assert up["ok"] and up["ready"], up
            prom = out["prometheus_url"]
            firing: list[dict[str, Any]] = []
            deadline = time.monotonic() + 240
            while time.monotonic() < deadline and not firing:
                time.sleep(10)
                with urllib.request.urlopen(f"{prom}/api/v1/alerts", timeout=10) as r:
                    alerts = json.loads(r.read())["data"]["alerts"]
                firing = [
                    a
                    for a in alerts
                    if a["labels"]["alertname"] == "UptimeProbeFailed"
                    and a["labels"].get("env") == "staging"
                    and a["state"] == "firing"
                ]
            assert firing, "UptimeProbeFailed did not fire for the down staging environment"
            with urllib.request.urlopen(
                f"{prom}/api/v1/query?query=probe_success%7Bjob%3D%22uptime%22%2Cenv%3D%22staging%22%7D",
                timeout=10,
            ) as r:
                values = [float(x["value"][1]) for x in json.loads(r.read())["data"]["result"]]
            assert values and all(v == 0 for v in values)
        finally:
            await call(c, "observability_down", project=slug, env="staging")
            subprocess.run(
                ["docker", "compose", "-p", f"{slug}-staging-observability", "down", "-v"],
                capture_output=True,
                cwd=root / "deploy",
            )
            subprocess.run(["docker", "network", "rm", network], capture_output=True)
