"""Deploy providers: the contract, the ssh-vm transport and the k8s manifests.

Fast tests run the delivery policy (deploy, automatic rollback, promotion) against a fake provider, check SSH
command construction and refusals, and inspect the Kubernetes manifests. With SDLC_SLOW_TESTS=1 and Docker,
``test_ssh_ship_to_a_real_docker_host`` starts a throw-away docker-in-docker host with sshd and ships an
image to it over SSH.
"""

from __future__ import annotations

import inspect
import os
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, ClassVar

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import PolicyError, SDLCError
from sdlc_forge.core.runner import RunResult
from sdlc_forge.services import deploy as dp
from sdlc_forge.services import environments as envs
from sdlc_forge.services import k8s, providers, sshremote
from sdlc_forge.services.common import get_project

from .test_phase3_backend import call, fails
from .test_phase6_delivery import _docker_running

CONTRACT = ("check", "ship", "up", "status", "logs", "down", "backup", "restore")


def _ok(stdout: str = "", exit_code: int = 0) -> RunResult:
    return RunResult(
        run_id="x", argv=[], cwd=".", exit_code=exit_code, stdout=stdout, stderr="", duration_seconds=0.0
    )


def test_every_provider_implements_the_contract() -> None:
    from sdlc_forge.services.aws_ecs import EcsProvider
    from sdlc_forge.services.azure_aca import AcaProvider
    from sdlc_forge.services.gcp_cloudrun import CloudRunProvider
    from sdlc_forge.services.knative import KnativeProvider

    classes = (
        providers.ComposeProvider,
        providers.SshProvider,
        k8s.K8sProvider,
        KnativeProvider,
        EcsProvider,
        AcaProvider,
        CloudRunProvider,
    )
    for cls in classes:
        for method in CONTRACT:
            impl = getattr(cls, method)
            assert impl is not getattr(providers.Provider, method), f"{cls.__name__}.{method} missing"
            assert inspect.iscoroutinefunction(impl)
    assert tuple(c.name for c in classes) == providers.PROVIDERS


# ---- the delivery policy against a fake provider -------------------------------------------------


class FakeProvider(providers.Provider):
    name = "fake"
    broken: ClassVar[set[str]] = set()
    calls: ClassVar[list[tuple[str, Any]]] = []

    async def check(self) -> dict[str, Any]:
        self.calls.append(("check", None))
        return {"target": "fake"}

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(("ship", sorted(images)))
        return {c: "shipped" for c in images}

    async def up(self, version: str) -> dict[str, Any]:
        self.calls.append(("up", version))
        if version in self.broken:
            out: dict[str, Any] = {"healthy": False, "reason": "backend stopped", "services": []}
            if version == "0.3.0":  # a one-shot service failed before the app started
                out["reason"] = "docker compose up failed"
                out["service_logs"] = {"migrate": ['FATAL:  password authentication failed for user "x"']}
            return out
        return {
            "healthy": True,
            "services": [{"service": "backend", "state": "running", "health": "healthy"}],
        }

    async def status(self) -> list[dict[str, Any]]:
        return []

    async def logs(self, service: str | None, lines: int) -> list[str]:
        return ["boom"]

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        return {"ok": True}

    async def backup(self, *, start_db: bool = False) -> dict[str, Any]:
        self.calls.append(("backup", start_db))
        return {"file": f"x/.sdlc/backups/{self.env.name}-1.dump"}

    async def restore(self, src: Path) -> dict[str, Any]:
        return {"ok": True}


async def test_deploy_policy_runs_through_the_contract(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Prov Demo", init_git=False))["slug"]
    FakeProvider.calls, FakeProvider.broken = [], {"0.2.0"}
    monkeypatch.setattr(providers, "get", lambda *a: FakeProvider(*a))

    async def fake_images(s: Any, w: Any, r: Any, p: Any, v: str, **_: Any) -> dict[str, Any]:
        return {
            "backend": {"image": f"local/x:{v}", "image_id": f"sha256:{v}", "build_id": "b", "built": False}
        }

    async def docker_ok(*_: Any) -> None:
        return None

    monkeypatch.setattr(dp, "ensure_images", fake_images)
    monkeypatch.setattr(dp.containers, "_docker_ready", docker_ok)
    monkeypatch.setattr("sdlc_forge.services.testing.smoke", lambda *a, **k: {"ok": True, "checks": []})
    with app.db.session() as s:
        p = get_project(s, slug)
        envs.get_env(s, p, "staging").url = "http://fake"
        first = await dp.deploy(
            s, app.vault, app.workspace, app.runner, app.procs, p, env_name="staging", version="0.1.0"
        )
        assert first["ok"] and [st["step"] for st in first["deployment"]["steps"]] == [
            "images",
            "ship",
            "start",
            "smoke",
        ]
        broken = await dp.deploy(
            s, app.vault, app.workspace, app.runner, app.procs, p, env_name="staging", version="0.2.0"
        )
        assert not broken["ok"] and broken["reason"] == "backend stopped" and broken["logs_tail"] == ["boom"]
        assert broken["rollback"]["to_version"] == "0.1.0" and broken["rollback"]["healthy"]
        assert ("backup", True) in FakeProvider.calls  # pre-deploy backup before replacing a healthy version
        assert [v for k, v in FakeProvider.calls if k == "up"] == ["0.1.0", "0.2.0", "0.1.0"]
        # promotion ships exactly the image ids that are healthy in the source environment
        envs.get_env(s, p, "prod").url = "http://fake-prod"
        promoted = await dp.promote(
            s, app.vault, app.workspace, app.runner, app.procs, p, from_env="staging", to_env="prod"
        )
        assert promoted["ok"] and promoted["deployment"]["version"] == "0.1.0"


# ---- ssh-vm ---------------------------------------------------------------------------------------


def test_ssh_settings_are_validated() -> None:
    assert sshremote.validate("deploy@vm.example.test", 22, None, None) == {
        "host": "deploy@vm.example.test",
        "port": 22,
    }
    for host in ("-oProxyCommand=calc", "a;b", "user@host name", "$(id)"):
        with pytest.raises(SDLCError):
            sshremote.validate(host, 22, None, None)
    for rd in ("../etc", "a/../../b", "x;rm", "-rf"):
        with pytest.raises(SDLCError):
            sshremote.validate("vm", 22, None, rd)
    with pytest.raises(SDLCError):
        sshremote.validate("vm", 0, None, None)


def test_runner_refuses_ssh_options_that_run_local_commands(app: App) -> None:
    if shutil.which("ssh") is None:
        pytest.skip("ssh not installed")
    for argv in (
        ["ssh", "-o", "ProxyCommand=calc", "vm"],
        ["ssh", "-oLocalCommand=x", "vm"],
        ["ssh", "-F", "cfg", "vm"],
        ["scp", "-S", "prog", "a", "vm:b"],
    ):
        with pytest.raises(PolicyError):
            app.runner.check(argv)
    app.runner.check(["ssh", "-o", "BatchMode=yes", "-p", "22", "--", "vm", "docker ps"])


async def test_ssh_commands_are_quoted_and_compose_is_routed(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Ssh Demo", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://vm.example.test")
        assert "provider='ssh-vm'" in await fails(
            c, "env_ssh_configure", project=slug, env="staging", host="vm"
        )
        out = await call(
            c,
            "env_ssh_configure",
            project=slug,
            env="vm",
            host="deploy@vm.example.test",
            port=2200,
            check=False,
        )
        assert out["remote_dir"] == f"sdlc-forge/{slug}-vm"
    seen: list[list[str]] = []

    async def capture(argv: list[str], **_: Any) -> RunResult:
        seen.append(list(argv))
        return _ok("[]")

    monkeypatch.setattr(app.runner, "run", capture)
    with app.db.session() as s:
        p = get_project(s, slug)
        await envs.compose(app.runner, app.workspace, p, "vm", "logs", "--tail", "5; rm -rf /")
        argv = seen[-1]
        assert (
            argv[0] == "ssh" and argv[argv.index("-p") + 1] == "2200" and argv[-2] == "deploy@vm.example.test"
        )
        assert "StrictHostKeyChecking=accept-new" in argv and "BatchMode=yes" in argv
        known = next(a for a in argv if a.startswith("UserKnownHostsFile="))
        assert known.endswith(f"{slug}/.sdlc/ssh/known_hosts")  # pinned per project, ~/.ssh untouched
        remote = argv[-1]
        assert remote.startswith(f"cd sdlc-forge/{slug}-vm && docker compose -p {slug}-vm -f compose.yaml")
        assert "'5; rm -rf /'" in remote  # values are shell-quoted


async def test_ssh_ship_skips_known_images_and_verifies_after_load(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Ship Demo", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://vm.example.test")
        await call(c, "env_ssh_configure", project=slug, env="vm", host="vm.example.test", check=False)
    remote_has: dict[str, bool] = {"a": True, "b": False}
    log: list[str] = []

    async def local_fp(r: Any, w: Any, p: Any, image: str) -> str:
        return f"fp-{image}"

    async def remote_fp(r: Any, w: Any, p: Any, e: Any, image: str) -> str | None:
        return f"fp-{image}" if remote_has[image] else None

    async def remote_run(r: Any, w: Any, p: Any, e: Any, words: list[str], **_: Any) -> RunResult:
        log.append(" ".join(words))
        if words[:2] == ["docker", "load"]:
            remote_has["b"] = True
        return _ok()

    async def put(r: Any, w: Any, p: Any, e: Any, local: str, name: str) -> RunResult:
        log.append(f"scp {local} {name}")
        return _ok()

    async def local_run(argv: list[str], **_: Any) -> RunResult:
        log.append(" ".join(argv[:3]))
        Path(argv[3]).write_bytes(b"tar")
        return _ok()

    monkeypatch.setattr(sshremote, "local_fingerprint", local_fp)
    monkeypatch.setattr(sshremote, "remote_fingerprint", remote_fp)
    monkeypatch.setattr(sshremote, "run", remote_run)
    monkeypatch.setattr(sshremote, "put", put)
    monkeypatch.setattr(app.runner, "run", local_run)
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "vm")
        out = await sshremote.ship_images(
            app.runner, app.workspace, p, e, {"x": {"image": "a"}, "y": {"image": "b"}}
        )
    assert out["x"].startswith("already on host") and out["y"].startswith("shipped")
    assert [line.split()[0] for line in log] == ["mkdir", "docker", "scp", "docker", "rm"]
    assert not list(app.workspace.project_path(slug, ".sdlc/ship").glob("*.tar"))  # local tarball removed


# ---- k8s -----------------------------------------------------------------------------------------


async def test_k8s_manifests_and_explicit_context(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Kube Demo", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        assert "DNS label" in await fails(
            c,
            "env_k8s_configure",
            project=slug,
            env="kube",
            context="docker-desktop",
            namespace="Bad_NS",
            check=False,
        )
        assert "context" in await fails(
            c, "env_k8s_configure", project=slug, env="kube", context="-x", check=False
        )
        out = await call(
            c,
            "env_k8s_configure",
            project=slug,
            env="kube",
            context="docker-desktop",
            public_port=8099,
            replicas=2,
            check=False,
        )
        assert out["k8s"]["namespace"] == f"{slug}-kube" and out["url"] == "http://127.0.0.1:8099"
    monkeypatch.setattr(k8s.containers, "surfaces", lambda p: ["backend", "frontend"])
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "kube")
        cfg = k8s.k8s_config(e)
        values = {
            "POSTGRES_USER": "kube_demo",
            "POSTGRES_DB": "kube_demo",
            "POSTGRES_PASSWORD": "pw-123",
            "SECRET_KEY": "sk-abc",
            "ENVIRONMENT": "kube",
            "LOG_LEVEL": "INFO",
            "REGISTRY": "local",
            "DATABASE_URL": "postgresql+psycopg://kube_demo:pw-123@db:5432/kube_demo",
        }
        docs = k8s.manifests(p, e, cfg, "1.2.3", values, "migrate-1-2-3-1")
        kinds = [(d["kind"], d["metadata"]["name"]) for d in docs]
        assert kinds[:2] == [("Namespace", f"{slug}-kube"), ("ConfigMap", "app-config")]
        assert ("StatefulSet", "db") in kinds and ("Job", "migrate-1-2-3-1") in kinds
        cm = docs[1]["data"]
        assert "pw-123" not in str(cm) and "sk-abc" not in str(cm) and "DATABASE_URL" not in cm
        dep = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
        assert set(dep) == {"backend", "frontend"} and dep["backend"]["spec"]["replicas"] == 2
        sc = dep["backend"]["spec"]["template"]["spec"]["containers"][0]["securityContext"]
        assert sc["runAsNonRoot"] and sc["readOnlyRootFilesystem"] and sc["capabilities"]["drop"] == ["ALL"]
        assert (
            dep["frontend"]["spec"]["template"]["spec"]["containers"][0]["image"]
            == f"local/{slug}-frontend:1.2.3"
        )
        public = next(d for d in docs if d["metadata"]["name"] == "public")
        # docker-desktop defaults to a managed port-forward, so the Service needs no load balancer
        assert cfg["expose"] == "port-forward" and public["spec"]["type"] == "ClusterIP"
        assert public["spec"]["ports"][0]["port"] == 8099
        lb = k8s.manifests(p, e, {**cfg, "expose": "loadbalancer"}, "1.2.3", values, "j")
        assert next(d for d in lb if d["metadata"]["name"] == "public")["spec"]["type"] == "LoadBalancer"
        assert k8s.validate("prod-cluster", "shop-prod", 8443, 2, "5Gi")["expose"] == "loadbalancer"
        assert public["spec"]["selector"]["app.kubernetes.io/component"] == "frontend"
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, e)
        secret = prov._secret(values).decode()  # type: ignore[attr-defined]
        assert "pw-123" in secret and "DATABASE_URL" in secret and "LOG_LEVEL" not in secret

        seen: list[list[str]] = []

        async def capture(argv: list[str], **_: Any) -> RunResult:
            seen.append(list(argv))
            # the jsonpath output: name|component|phase|ready...|restarts...|waiting reasons|image
            return _ok(
                "backend-1|backend|Running|true|1||local/x\nmigrate-9|migrate|Succeeded|false|0||local/x\n"
            )

        monkeypatch.setattr(app.runner, "run", capture)
        pods = await prov.status()
        assert pods == [
            {
                "service": "backend",
                "pod": "backend-1",
                "state": "running",
                "health": "healthy",
                "exit_code": None,
                "image": "local/x",
                "restarts": 1,
            },
            {
                "service": "migrate",
                "pod": "migrate-9",
                "state": "exited",
                "health": "",
                "exit_code": 0,
                "image": "local/x",
                "restarts": 0,
            },
        ]
        pending = k8s.parse_pods("web-1|frontend|Pending|false|3|ImagePullBackOff|x\n")[0]
        assert pending["health"] == "ImagePullBackOff" and pending["restarts"] == 3
        pods = k8s.parse_pods(
            "old-1|backend|Running|false|0||x|2026-12-07T00:00:00Z|\n"  # being deleted: left out
            "rev-1|backend|Running|true true|0||x||backend-v1\n"
        )
        assert [x["pod"] for x in pods] == ["rev-1"] and pods[0]["revision"] == "backend-v1"
        await prov.logs("backend", 5)
        assert all(a[:3] == ["kubectl", "--context", "docker-desktop"] for a in seen)
        e.config = {**e.config, "k8s": {**cfg, "context": "prod-cluster"}}
        with pytest.raises(SDLCError, match="image_push"):
            await prov.ship({"backend": {}})


async def test_compose_only_features_refuse_other_providers(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Guard Demo", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://vm.example.test")
        assert "uses ssh-vm" in await fails(c, "dast_scan", project=slug, env="vm")
        assert "env_ssh_configure" in await fails(c, "deploy", project=slug, env="vm")


# ---- slow: a real SSH host -----------------------------------------------------------------------

VM_DOCKERFILE = """FROM docker:27-dind
RUN apk upgrade --no-cache openssh-client-default openssh-client-common openssh-keygen \\
 && apk add --no-cache openssh-server && ssh-keygen -A \\
 && sed -i 's/^#\\\\?PermitRootLogin.*/PermitRootLogin prohibit-password/' /etc/ssh/sshd_config \\
 && mkdir -p /root/.ssh && chmod 700 /root/.ssh && passwd -u root 2>/dev/null || true
COPY key.pub /root/.ssh/authorized_keys
RUN chmod 600 /root/.ssh/authorized_keys
ENTRYPOINT ["sh", "-c", "/usr/sbin/sshd && exec dockerd-entrypoint.sh"]
"""


@pytest.mark.skipif(
    os.environ.get("SDLC_SLOW_TESTS") != "1" or not _docker_running() or shutil.which("ssh-keygen") is None,
    reason="needs SDLC_SLOW_TESTS=1, a running Docker engine and ssh-keygen",
)
async def test_ssh_ship_to_a_real_docker_host(app: App, tmp_path: Path) -> None:
    name = f"sdlc-forge-test-vm-{int(time.time())}"
    (tmp_path / "Dockerfile").write_text(VM_DOCKERFILE, encoding="utf-8")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "key")], check=True)
    subprocess.run(
        ["docker", "build", "-q", "-t", "sdlc-forge-test-vm", str(tmp_path)], check=True, capture_output=True
    )
    subprocess.run(["docker", "pull", "-q", "alpine:3.20"], check=True, capture_output=True)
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
            "127.0.0.1:2299:22",
            "sdlc-forge-test-vm",
        ],
        check=True,
        capture_output=True,
    )
    try:
        async with Client(app.server) as c:
            slug = (await call(c, "project_create", name="Real Ssh", init_git=False))["slug"]
            await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="http://127.0.0.1:1")
            for _ in range(30):
                out = await call(
                    c,
                    "env_ssh_configure",
                    project=slug,
                    env="vm",
                    host="root@127.0.0.1",
                    port=2299,
                    identity_file=str(tmp_path / "key"),
                )
                if out["check"].get("docker"):
                    break
                time.sleep(2)
            assert str(out["check"].get("docker", "")).startswith("27."), out["check"]
        with app.db.session() as s:
            p = get_project(s, slug)
            e = envs.get_env(s, p, "vm")
            first = await sshremote.ship_images(
                app.runner, app.workspace, p, e, {"x": {"image": "alpine:3.20"}}
            )
            assert first["x"].startswith("shipped")
            again = await sshremote.ship_images(
                app.runner, app.workspace, p, e, {"x": {"image": "alpine:3.20"}}
            )
            assert again["x"].startswith("already on host")
        known = app.workspace.project_path(slug, ".sdlc/ssh/known_hosts").read_text(encoding="utf-8")
        assert "[127.0.0.1]:2299" in known
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)


async def test_backup_names_are_unique_within_a_second(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Dump Demo", init_git=False))["slug"]
    with app.db.session() as s:
        p = get_project(s, slug)
        prov = providers.ComposeProvider(
            s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "staging")
        )
        names = set()
        for _ in range(3):  # same second: each still gets its own file
            _, dest = prov._backup_path()
            dest.write_bytes(b"x")
            names.add(dest.name)
        assert len(names) == 3 and all(n.startswith("staging-") and n.endswith(".dump") for n in names)


async def test_a_failed_one_shot_service_is_diagnosed(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """migrate failing (e.g. the database volume has an older password) is explained from its own logs."""
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Prov Migrate", init_git=False))["slug"]
    FakeProvider.calls, FakeProvider.broken = [], {"0.3.0"}
    monkeypatch.setattr(providers, "get", lambda *a: FakeProvider(*a))

    async def fake_images(s: Any, w: Any, r: Any, p: Any, v: str, **_: Any) -> dict[str, Any]:
        return {
            "backend": {"image": f"local/x:{v}", "image_id": f"sha256:{v}", "build_id": "b", "built": False}
        }

    async def docker_ok(*_: Any) -> None:
        return None

    monkeypatch.setattr(dp, "ensure_images", fake_images)
    monkeypatch.setattr(dp.containers, "_docker_ready", docker_ok)
    with app.db.session() as s:
        p = get_project(s, slug)
        out = await dp.deploy(
            s, app.vault, app.workspace, app.runner, app.procs, p, env_name="staging", version="0.3.0"
        )
        assert not out["ok"] and out["service_logs"]["migrate"]
        assert "remove_volumes" in out["hint"]
