"""Scheduled backups next to remote environments: a sidecar on the SSH host, a CronJob on Kubernetes.

Fast tests check the generated compose file and Kubernetes documents (the dump script, retention, the
off-site copy and when the target can reach the bucket) and the refusal on managed cloud platforms. With
``SDLC_SLOW_TESTS=1`` and Docker, ``test_ssh_vm_backups_run_on_the_host`` starts a throw-away
docker-in-docker host with sshd and a PostgreSQL on the app network there, and checks that ``backup_up``
writes a real dump on the host.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import containers, offsite, sshremote
from sdlc_forge.services import environments as envs
from sdlc_forge.services import scheduled_backups as sched
from sdlc_forge.services.common import get_project

from .test_phase3_backend import call, fails
from .test_phase6_delivery import _docker_running
from .test_phase9_providers import VM_DOCKERFILE


def _set_offsite(app: App, slug: str, env_name: str, **cfg: Any) -> None:
    with app.db.session() as s:
        e = envs.get_env(s, get_project(s, slug), env_name)
        e.config = {
            **(e.config or {}),
            "offsite": {"bucket": "bk", "prefix": "sdlc", "region": "us-east-1", "keep_days": 9, **cfg},
        }


def _cronjob(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return next(d for d in docs if d["kind"] == "CronJob")


async def test_schedule_on_ssh_vm_k8s_and_refused_on_cloud(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Sched Demo", init_git=False))["slug"]
        root = app.workspace.project_dir(slug)

        # ssh-vm: the compose sidecar runs on the host, dumps stay next to the environment's files there
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://vm.example.test")
        out = await call(c, "backup_schedule", project=slug, env="vm", interval_hours=6, keep_days=7)
        assert out["file"].endswith("deploy/compose.backup.vm.yaml") and out["rpo_hours"] == 6
        assert "on the host" in out["dumps"] and "not configured" in out["offsite"]
        doc = yaml.safe_load((root / "deploy/compose.backup.vm.yaml").read_text(encoding="utf-8"))
        svc = doc["services"]["backup"]
        assert svc["volumes"] == ["./backups:/backups"] and svc["networks"] == ["app"]
        assert svc["environment"]["INTERVAL_SECONDS"] == "21600" and svc["environment"]["KEEP_DAYS"] == "7"
        assert svc["entrypoint"][2] == sched.dump_script(compose=True, loop=True)
        assert "$${ENVIRONMENT}" in svc["entrypoint"][2] and "offsite" not in doc["services"]
        assert not (root / "deploy/compose.backup.yaml").exists()  # the local sidecar is separate

        # k8s: a CronJob writing to a PVC, hardened, credentials from the app's Secret
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", check=False)
        assert "divide 24" in await fails(c, "backup_schedule", project=slug, env="kube", interval_hours=5)
        out = await call(c, "backup_schedule", project=slug, env="kube", interval_hours=6, keep_days=7)
        assert out["file"].endswith("deploy/k8s/backup.kube.yaml") and sched.PVC in out["dumps"]
        docs = list(yaml.safe_load_all((root / "deploy/k8s/backup.kube.yaml").read_text(encoding="utf-8")))
        assert [d["kind"] for d in docs] == ["PersistentVolumeClaim", "CronJob"]
        cj = _cronjob(docs)
        assert cj["spec"]["schedule"] == "17 */6 * * *" and cj["spec"]["concurrencyPolicy"] == "Forbid"
        pod = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert "initContainers" not in pod and pod["automountServiceAccountToken"] is False
        (dump,) = pod["containers"]
        assert dump["command"][2] == sched.dump_script(compose=False, loop=False)
        assert "exit 1" in dump["command"][2]  # a failed dump fails the Job (visible in the CronJob)
        assert dump["securityContext"]["readOnlyRootFilesystem"] is True
        password = next(e for e in dump["env"] if e["name"] == "PGPASSWORD")
        assert password["valueFrom"]["secretKeyRef"] == {"name": "app-secrets", "key": "POSTGRES_PASSWORD"}
        assert {"name": "KEEP_DAYS", "value": "7"} in dump["env"]
        assert {d["metadata"]["namespace"] for d in docs} == {f"{slug}-kube"}

        # knative shares the k8s database: the same CronJob
        await call(c, "env_create", project=slug, name="kn", provider="knative")
        await call(c, "env_knative_configure", project=slug, env="kn", check=False)
        out = await call(c, "backup_schedule", project=slug, env="kn", interval_hours=24, keep_days=3)
        kn = list(yaml.safe_load_all((root / "deploy/k8s/backup.kn.yaml").read_text(encoding="utf-8")))
        assert _cronjob(kn)["spec"]["schedule"] == "17 3 * * *"

        # managed platforms: their own automated backups
        await call(c, "env_create", project=slug, name="run", provider="gcp-cloudrun")
        assert "automated backups" in await fails(c, "backup_schedule", project=slug, env="run")
        assert "automated backups" in await fails(c, "backup_up", project=slug, env="run")
    ops_file = root / ".sdlc/ops.json"
    assert ops_file.is_file()


async def test_offsite_copy_only_where_the_target_reaches_the_bucket(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Reach Demo", init_git=False))["slug"]
        root = app.workspace.project_dir(slug)
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://vm.example.test")
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", check=False)
        await call(c, "env_create", project=slug, name="remote", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="remote", context="prod-cluster", check=False)
        for name in ("vm", "kube", "remote"):
            _set_offsite(app, slug, name, managed=True)

        # the managed MinIO runs on this machine: an SSH host or a remote cluster cannot reach it
        out = await call(c, "backup_schedule", project=slug, env="vm")
        assert "cannot reach" in out["offsite"]
        assert (
            "offsite"
            not in yaml.safe_load((root / "deploy/compose.backup.vm.yaml").read_text(encoding="utf-8"))[
                "services"
            ]
        )
        out = await call(c, "backup_schedule", project=slug, env="remote")
        assert "cannot reach" in out["offsite"]

        # Docker Desktop's cluster reaches it through host.docker.internal: dump first, then copy
        out = await call(c, "backup_schedule", project=slug, env="kube", interval_hours=12)
        assert "copied to the off-site bucket" in out["offsite"]
        docs = list(yaml.safe_load_all((root / "deploy/k8s/backup.kube.yaml").read_text(encoding="utf-8")))
        pod = _cronjob(docs)["spec"]["jobTemplate"]["spec"]["template"]["spec"]
        assert [x["name"] for x in pod["initContainers"]] == ["pg-dump"]
        (copy,) = pod["containers"]
        env = {e["name"]: e for e in copy["env"]}
        assert (
            env["RCLONE_CONFIG_OFF_ENDPOINT"]["value"]
            == f"http://host.docker.internal:{offsite.MINIO_PORTS[0]}"
        )
        assert (
            env["RCLONE_CONFIG_OFF_ACCESS_KEY_ID"]["valueFrom"]["secretKeyRef"]["name"]
            == sched.OFFSITE_SECRET
        )
        assert "value" not in env["RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY"]  # never in the file
        assert "--min-age 9d" in copy["command"][2] and "kube-*.dump" in copy["command"][2]
        assert {"name": "backups", "mountPath": "/backups", "readOnly": True} in copy["volumeMounts"]

        # a real bucket is reachable from anywhere
        _set_offsite(app, slug, "vm", managed=False, endpoint="https://s3.eu-west-1.amazonaws.com")
        await call(c, "backup_schedule", project=slug, env="vm")
        doc = yaml.safe_load((root / "deploy/compose.backup.vm.yaml").read_text(encoding="utf-8"))
        side = doc["services"]["offsite"]
        assert side["environment"]["RCLONE_CONFIG_OFF_ENDPOINT"] == "https://s3.eu-west-1.amazonaws.com"
        assert side["environment"]["RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY"] == "${OFFSITE_SECRET_KEY:?}"
        assert side["volumes"] == ["./backups:/backups:ro"]


def test_cron_schedules() -> None:
    assert sched.cron_schedule(1) == "17 * * * *"
    assert sched.cron_schedule(8) == "17 */8 * * *"
    assert sched.cron_schedule(48) == "17 3 */2 * *"
    for bad in (5, 25, 36, 192):
        with pytest.raises(Exception, match="interval_hours"):
            sched.cron_schedule(bad)


# ---- slow: a real SSH host --------------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("SDLC_SLOW_TESTS") != "1" or not _docker_running() or shutil.which("ssh-keygen") is None,
    reason="needs SDLC_SLOW_TESTS=1, a running Docker engine and ssh-keygen",
)
async def test_ssh_vm_backups_run_on_the_host(app: App, tmp_path: Path) -> None:
    name = f"sdlc-forge-test-bkvm-{int(time.time())}"
    (tmp_path / "Dockerfile").write_text(VM_DOCKERFILE, encoding="utf-8")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "key")], check=True)
    subprocess.run(
        ["docker", "build", "-q", "-t", "sdlc-forge-test-vm", str(tmp_path)], check=True, capture_output=True
    )
    subprocess.run(["docker", "pull", "-q", sched.POSTGRES_IMAGE], check=True, capture_output=True)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            name,
            "--privileged",
            "-e",
            "DOCKER_TLS_CERTDIR=",
            "-p",
            "127.0.0.1:2298:22",
            "sdlc-forge-test-vm",
        ],
        check=True,
        capture_output=True,
    )

    def on_host(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["docker", "exec", name, *args], capture_output=True, text=True, timeout=120)

    try:
        async with Client(app.server) as c:
            slug = (await call(c, "project_create", name="Bk Vm", init_git=False))["slug"]
            await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://127.0.0.1:1")
            await call(c, "secrets_bootstrap", project=slug, env="vm")
            for _ in range(30):
                out = await call(
                    c,
                    "env_ssh_configure",
                    project=slug,
                    env="vm",
                    host="root@127.0.0.1",
                    port=2298,
                    identity_file=str(tmp_path / "key"),
                )
                if out["check"].get("docker"):
                    break
                time.sleep(2)
            with app.db.session() as s:
                p = get_project(s, slug)
                e = envs.get_env(s, p, "vm")
                shipped = await sshremote.ship_images(
                    app.runner, app.workspace, p, e, {"db": {"image": sched.POSTGRES_IMAGE}}
                )
                assert shipped["db"].startswith(("shipped", "already")), shipped
                values = envs.render(s, app.vault, app.workspace, p, "vm")
            env_text = envs.env_file(app.workspace, p, "vm").read_text(encoding="utf-8")
            password = next(
                line.split("=", 1)[1]
                for line in env_text.splitlines()
                if line.startswith("POSTGRES_PASSWORD=")
            )
            db = containers.db_name(p)
            network = f"{slug}-vm_internal"
            # what a deploy leaves on the host: the app network and its database, reachable as "db"
            assert on_host("docker", "network", "create", network).returncode == 0
            started = on_host(
                "docker", "run", "-d", "--name", "pg", "--network", network, "--network-alias", "db",
                "-e", f"POSTGRES_USER={db}", "-e", f"POSTGRES_DB={db}", "-e", f"POSTGRES_PASSWORD={password}",
                sched.POSTGRES_IMAGE,
            )  # fmt: skip
            assert started.returncode == 0, started.stderr
            for _ in range(30):
                if on_host("docker", "exec", "pg", "pg_isready", "-U", db).returncode == 0:
                    break
                time.sleep(2)
            assert values

            await call(c, "backup_schedule", project=slug, env="vm", interval_hours=1, keep_days=2)
            up = await call(c, "backup_up", project=slug, env="vm")
            assert up["ok"], up
            folder = sshremote.remote_dir(p, e)
            listing = ""
            for _ in range(30):
                listing = on_host("sh", "-c", f"ls ~/{folder}/backups").stdout
                if ".dump" in listing and ".part" not in listing:
                    break
                time.sleep(2)
            assert "vm-" in listing and listing.strip().endswith(".dump"), listing
            logs = on_host("docker", "logs", f"{slug}-vm-backup-backup-1").stdout
            assert "backup ok" in logs, logs
            down = await call(c, "backup_down", project=slug, env="vm")
            assert down["ok"], down
            assert ".dump" in on_host("sh", "-c", f"ls ~/{folder}/backups").stdout  # dumps are kept
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
