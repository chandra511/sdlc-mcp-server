"""Deploy strategies (blue-green, canary, Helm), off-site backups and monitoring of remote environments.

Fast tests cover the generated compose/Kubernetes documents, the delivery policy's use of ``finalize`` and
``revert``, the rclone/MinIO wiring, the Helm chart (``helm lint`` / ``helm template`` when helm is on PATH)
and the Prometheus configuration per provider. The live tests are in ``test_deploy_strategies_live.py``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, ClassVar

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import PolicyError
from sdlc_forge.core.runner import RunResult
from sdlc_forge.services import bluegreen, containers, k8s, k8s_rollouts, monitoring, offsite, providers
from sdlc_forge.services import deploy as dp
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import get_project

from .test_phase3_backend import _design, call, fails
from .test_phase9_providers import FakeProvider


def _ok(stdout: str = "", exit_code: int = 0, stderr: str = "") -> RunResult:
    return RunResult(
        run_id="x", argv=[], cwd=".", exit_code=exit_code, stdout=stdout, stderr=stderr, duration_seconds=0.0
    )


# ---- blue-green on compose ---------------------------------------------------------------------------------


async def test_bluegreen_compose_document(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "frontend_scaffold", project=slug)
        await call(c, "compose_generate", project=slug)
        strat = await call(c, "cd_strategy_set", project=slug, env="staging", strategy="blue-green")
        assert strat["carried_out"] and "backward compatible" in strat["migrations"]
        await call(c, "secrets_bootstrap", project=slug, env="staging")
    with app.db.session() as s:
        p = get_project(s, slug)
        env = envs.get_env(s, p, "staging")
        assert bluegreen.enabled(env)
        doc = bluegreen.compose_doc(p)
        svc = doc["services"]
        assert {
            "db",
            "migrate",
            "edge",
            "backend_blue",
            "backend_green",
            "frontend_blue",
            "frontend_green",
        } <= set(svc)
        assert svc["migrate"]["profiles"] == ["jobs"]  # only run explicitly, once per deploy
        # each color's frontend sees only its own backend as "backend"; the edge reaches entry-<color>
        assert svc["backend_blue"]["networks"]["blue"]["aliases"] == ["backend"]
        assert svc["backend_blue"]["networks"]["internal"]["aliases"] == ["backend"]
        assert svc["frontend_green"]["networks"] == {"green": {"aliases": ["entry-green"]}}
        assert "internal" not in svc["frontend_blue"]["networks"]
        assert svc["edge"]["networks"] == ["blue", "green"] and svc["edge"]["read_only"]
        assert (
            "${BLUE_TAG:?}" in svc["backend_blue"]["image"]
            and "${GREEN_TAG:?}" in svc["frontend_green"]["image"]
        )
        start = svc["edge"]["entrypoint"][2]
        assert '"$$LIVE_COLOR"' in start and "$$live_upstream" in start and "entry-%s:8080" in start
        assert doc["configs"]["edge"] == {"file": f"./{bluegreen.EDGE_FILE}"}  # read-only: no inline content
        assert "proxy_pass $live_upstream;" in bluegreen.edge_conf() and "$$" not in bluegreen.edge_conf()
        # the switch script runs through sh -c (no compose interpolation): single $
        switch = bluegreen.upstream_script("green", 8080)
        assert "$live_upstream" in switch and "$$" not in switch and switch.endswith("upstream.conf")
        # env file values follow the stored state
        env.config = {**env.config, "bluegreen": {"live": "green", "blue": "1.0.0", "green": "1.1.0"}}
        assert bluegreen.render_values(env, "1.2.0") == {
            "LIVE_COLOR": "green",
            "BLUE_TAG": "1.0.0",
            "GREEN_TAG": "1.1.0",
        }
        env.config = {**env.config, "bluegreen": {"live": "blue", "blue": "1.0.0"}}
        assert bluegreen.render_values(env, "1.0.0")["GREEN_TAG"] == "1.0.0"  # never deployed: live tag
        rendered = envs.render(s, app.vault, app.workspace, p, "staging")
        text = (app.workspace.project_dir(slug) / rendered["file"].split("/", 1)[1]).read_text(
            encoding="utf-8"
        )
        assert "LIVE_COLOR=blue" in text and "BLUE_TAG=1.0.0" in text
        args = envs._compose_args(app.workspace, p, "staging")
        assert args[args.index("-f") + 1].endswith(bluegreen.FILE) and args.count("-f") == 1
        env.provider = "ssh-vm"
        assert "compose.bluegreen.yaml" in providers.sshremote.compose_words(p, env, "ps")
        env.provider = "compose"
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, env)
        assert prov.effective_strategy("blue-green") == "blue-green"
        assert prov.effective_strategy("canary") == "canary"  # the idle color takes a share first


class FinalizingProvider(FakeProvider):
    """Healthy start, but the canary analysis fails for some versions; revert is recorded."""

    reject: ClassVar[set[str]] = set()
    strategies = ("recreate", "canary")

    async def finalize(self, version: str) -> dict[str, Any]:
        self.calls.append(("finalize", version))
        if version in self.reject:
            return {"ok": False, "reason": "canary analysis failed", "analysis": {"error_ratio": 0.5}}
        return {"ok": True, "promoted": version}

    async def revert(self, version: str) -> dict[str, Any]:
        self.calls.append(("revert", version))
        return {"healthy": True, "services": [], "canary": {"note": "canary removed"}}


async def test_policy_promotes_or_reverts(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Canary Policy", init_git=False))["slug"]
        await call(c, "cd_strategy_set", project=slug, env="staging", strategy="canary", canary_weight=25)
        assert "canary_weight" in await fails(
            c, "cd_strategy_set", project=slug, env="staging", strategy="canary", canary_weight=80
        )
    FinalizingProvider.calls, FinalizingProvider.broken, FinalizingProvider.reject = [], set(), {"0.2.0"}
    monkeypatch.setattr(providers, "get", lambda *a: FinalizingProvider(*a))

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
        env = envs.get_env(s, p, "staging")
        env.url = "http://fake"
        assert env.config["canary_settings"] == {"weight": 25, "max_error_ratio": 0.05}
        first = await dp.deploy(
            s, app.vault, app.workspace, app.runner, app.procs, p, env_name="staging", version="0.1.0"
        )
        assert first["ok"] and first["deployment"]["strategy"] == "canary"
        assert [st["step"] for st in first["deployment"]["steps"]][-1] == "promote"
        bad = await dp.deploy(
            s, app.vault, app.workspace, app.runner, app.procs, p, env_name="staging", version="0.2.0"
        )
        assert not bad["ok"] and bad["reason"] == "canary analysis failed"
        assert bad["deployment"]["status"] == "rolled_back"
        assert ("revert", "0.1.0") in FinalizingProvider.calls
        assert [k for k, _ in FinalizingProvider.calls].count("up") == 2  # revert does not start 0.1.0 again
        hist = dp.history(s, p, "staging", 5)
        rb = next(h for h in hist if h.get("rollback_of"))
        assert rb["steps"][0]["canary"] == {"note": "canary removed"}


async def call_history(app: App, slug: str) -> list[dict[str, Any]]:
    with app.db.session() as s:
        return dp.history(s, get_project(s, slug), "staging", 5)


# ---- Kubernetes: blue-green, canary ------------------------------------------------------------------------


async def test_k8s_rollout_documents(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Kube Rollouts", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        out = await call(
            c,
            "env_k8s_configure",
            project=slug,
            env="kube",
            context="docker-desktop",
            renderer="helm",
            check=False,
        )
        assert out["k8s"]["renderer"] == "helm"
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "kube")
        p.stack = {**(p.stack or {}), "frontend": {"framework": "react"}}
        (app.workspace.project_dir(slug) / "backend").mkdir(exist_ok=True)
        (app.workspace.project_dir(slug) / "frontend").mkdir(exist_ok=True)
        cfg = {**e.config["k8s"], "renderer": "kubectl"}
        values = {"POSTGRES_USER": "u", "POSTGRES_DB": "u", "POSTGRES_PASSWORD": "pw", "DATABASE_URL": "x"}
        docs = k8s.manifests(p, e, cfg, "2.0.0", values, "migrate-2")
        base, deployments, services = k8s_rollouts.split(docs)
        assert set(services) == {"backend", "public"}
        assert not any(d["kind"] == "Deployment" for d in base) and any(d["kind"] == "Job" for d in base)
        green = k8s_rollouts.tracked(deployments["backend"], "green", 3)
        assert green["metadata"]["name"] == "backend-green" and green["spec"]["replicas"] == 3
        assert green["spec"]["selector"]["matchLabels"][k8s_rollouts.TRACK] == "green"
        assert green["spec"]["template"]["metadata"]["labels"][k8s_rollouts.TRACK] == "green"
        assert k8s_rollouts.TRACK not in deployments["backend"]["spec"]["selector"]["matchLabels"]  # a copy
        sel = k8s_rollouts.selecting(services["public"], "green")["spec"]["selector"]
        assert sel[k8s_rollouts.TRACK] == "green" and sel["app.kubernetes.io/component"] in (
            "frontend",
            "backend",
        )
        assert k8s_rollouts.canary_replicas(1, 20) == 1 and k8s_rollouts.canary_replicas(4, 20) == 1
        assert k8s_rollouts.canary_replicas(6, 25) == 2
        metrics = (
            'http_requests_total{method="GET",route="/healthz",status="200"} 18.0\n'
            'http_requests_total{method="GET",route="/api/v1/x",status="503"} 2.0\n'
            "# HELP other\nhttp_requests_in_progress 1.0\n"
        )
        assert k8s_rollouts.error_ratio(metrics) == (20.0, 2.0)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, e)
        assert prov.effective_strategy("canary") == "rolling"  # helm releases are rolling updates
        e.config = {**e.config, "k8s": cfg}
        assert prov.effective_strategy("canary") == "canary"
        assert prov.effective_strategy("recreate") == "rolling"
        vals = k8s_rollouts.chart_values(prov, "2.0.0")  # type: ignore[arg-type]
        assert vals["backend"]["image"] == {"repository": f"local/{slug}-backend", "tag": "2.0.0"}
        assert vals["publicService"]["target"] == sel["app.kubernetes.io/component"]
        assert vals["existingSecret"] == "app-secrets"


async def test_k8s_logs_by_label_and_pod_proxy(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Kube Probe", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", check=False)
    seen: list[list[str]] = []

    async def capture(argv: list[str], **_: Any) -> RunResult:
        seen.append(list(argv))
        return _ok("ok")

    monkeypatch.setattr(app.runner, "run", capture)
    with app.db.session() as s:
        p = get_project(s, slug)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "kube"))
        await prov.logs("backend", 5)
        assert "-l" in seen[-1] and "app.kubernetes.io/component=backend" in seen[-1]
        ok, _ = await k8s_rollouts.pod_get(prov, "backend-green-1", 8000, "/readyz")  # type: ignore[arg-type]
        assert ok and seen[-1][-2:] == [
            "--raw",
            f"/api/v1/namespaces/{slug}-kube/pods/backend-green-1:8000/proxy/readyz",
        ]


# ---- Helm chart --------------------------------------------------------------------------------------------


async def test_helm_chart_lints_and_renders(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        await call(c, "frontend_scaffold", project=slug)
        await call(c, "k8s_manifests_generate", project=slug, host="shop.example.com")
    chart = app.workspace.project_dir(slug) / "deploy" / "helm" / slug
    values = yaml.safe_load((chart / "values.yaml").read_text(encoding="utf-8"))
    assert values["backend"]["uid"] == 10001 and values["frontend"]["uid"] == 101
    assert values["backendServiceAlias"] is True and values["publicService"]["enabled"] is False
    extra = (chart / "templates" / "services-extra.yaml").read_text(encoding="utf-8")
    assert "name: backend" in extra and "name: public" in extra
    if shutil.which("helm") is None:
        pytest.skip("helm is not installed (https://github.com/helm/helm/releases)")
    lint = subprocess.run(["helm", "lint", str(chart)], capture_output=True, text=True)
    assert lint.returncode == 0, lint.stdout + lint.stderr
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "demo",
            str(chart),
            "--set",
            "backend.image.tag=1.2.3",
            "--set",
            "existingConfigMap=app-config",
            "--set",
            "publicService.enabled=true",
        ],
        capture_output=True,
        text=True,
    )
    assert rendered.returncode == 0, rendered.stderr
    docs = [d for d in yaml.safe_load_all(rendered.stdout) if d]
    kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
    assert {("Deployment", "demo-backend"), ("Service", "backend"), ("Service", "public")} <= kinds
    dep = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "demo-backend")
    pod = dep["spec"]["template"]["spec"]
    assert pod["securityContext"]["runAsUser"] == 10001
    assert pod["containers"][0]["image"].endswith(":1.2.3")
    assert {"configMapRef": {"name": "app-config"}} in pod["containers"][0]["envFrom"]
    with pytest.raises(PolicyError):
        app.runner.check(["helm", "upgrade", "x", "y", "--post-renderer", "evil"])
    with pytest.raises(PolicyError):
        app.runner.check(["helm", "plugin", "install", "x"])


# ---- off-site backups --------------------------------------------------------------------------------------


async def test_offsite_settings_and_client(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Offsite Demo", init_git=False))["slug"]
        assert "access_key" in await fails(
            c, "offsite_configure", project=slug, env="prod", endpoint="https://s3.example.com"
        )
        assert "without credentials" in await fails(
            c, "offsite_configure", project=slug, env="prod", endpoint="https://k:s@s3.example.com"
        )
        assert "bucket" in await fails(c, "offsite_configure", project=slug, env="prod", bucket="Bad_Bucket")
        assert "offsite_configure" in await fails(c, "offsite_list", project=slug, env="prod")
    seen: list[tuple[list[str], dict[str, str] | None]] = []

    async def capture(argv: list[str], **kw: Any) -> RunResult:
        seen.append((list(argv), kw.get("env")))
        if "lsjson" in argv:
            return _ok('[{"Name":"prod-20261201-000000.dump","Size":10,"ModTime":"2026-12-01T00:00:00Z"}]')
        return _ok()

    monkeypatch.setattr(app.runner, "run", capture)
    with app.db.session() as s:
        p = get_project(s, slug)
        out = await offsite.configure(
            s,
            app.vault,
            app.workspace,
            app.runner,
            p,
            "prod",
            endpoint="http://127.0.0.1:9000",
            bucket="team-backups",
            access_key="AKIAEXAMPLE0000000",
            secret_key="very-secret-value",
            region="eu-west-1",
            prefix=None,
            keep_days=7,
        )
        assert out["reachable"] and out["offsite"]["prefix"] == slug
        argv, env = seen[-1]
        assert argv[:3] == ["docker", "run", "--rm"] and "rclone/rclone" in " ".join(argv)
        assert "very-secret-value" not in " ".join(argv)  # credentials travel in the environment only
        assert env is not None and env["RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY"] == "very-secret-value"
        assert env["RCLONE_CONFIG_OFF_ENDPOINT"] == "http://host.docker.internal:9000"
        assert argv[-2:] == ["mkdir", "off:team-backups"]
        e = envs.get_env(s, p, "prod")
        pushed = await offsite.push(
            s, app.vault, app.workspace, app.runner, p, e, "x/prod-20261205-101010.dump"
        )
        assert pushed["ok"] and pushed["object"] == f"s3://team-backups/{slug}/prod/prod-20261205-101010.dump"
        assert (
            seen[-1][0][-6:] == ["--min-age", "7d", "--include", "prod-*.dump", "-v"][-6:]
            or "7d" in seen[-1][0]
        )
        listed = await offsite.listing(s, app.vault, app.workspace, app.runner, p, "prod")
        assert listed["backups"][0]["name"] == "prod-20261201-000000.dump"
        side = offsite.sidecar(e)
        assert side is not None and side["environment"]["RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY"].startswith(
            "${OFFSITE_SECRET_KEY"
        )
        assert "--min-age 7d" in side["entrypoint"][2]
        managed = {**e.config["offsite"], "managed": True}
        assert offsite.container_endpoint(managed) == f"http://{offsite.MINIO_NAME}:9000"
        assert (
            offsite.rclone_env(
                {**managed, "endpoint": "https://s3.eu-west-1.amazonaws.com", "managed": False}, "a", "b"
            )["RCLONE_CONFIG_OFF_PROVIDER"]
            == "AWS"
        )
    with app.db.session() as s:
        p = get_project(s, slug)
        sched = await _schedule(app, slug)
        assert "copied to the off-site bucket" in sched["offsite"]
        doc = yaml.safe_load(
            (app.workspace.project_dir(slug) / "deploy/compose.backup.yaml").read_text(encoding="utf-8")
        )
        assert "offsite" in doc["services"]
        user, password = offsite.minio_credentials(app.vault)
        assert offsite.minio_credentials(app.vault) == (user, password)  # generated once
        assert password not in offsite._minio_state(app.vault).read_text(encoding="utf-8")


async def _schedule(app: App, slug: str) -> dict[str, Any]:
    from sdlc_forge.services import ops

    with app.db.session() as s:
        return ops.backup_schedule(s, app.workspace, get_project(s, slug), "prod", 24, 14)


def test_backup_age_from_the_file_name(tmp_path: Path) -> None:
    from sdlc_forge.services import ops

    f = tmp_path / "prod-20200101-000000.dump"
    f.write_bytes(b"x")
    assert ops._backup_age_hours(f) > 24 * 365  # the stamp, not the fresh mtime of a downloaded copy


# ---- monitoring next to remote environments ----------------------------------------------------------------


async def test_monitoring_for_k8s_and_ssh(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        (root / "backend/app/core").mkdir(parents=True, exist_ok=True)
        (root / "backend/app/core/metrics.py").write_text("# stub\n", encoding="utf-8")
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", check=False)
        await call(c, "env_create", project=slug, name="vm", provider="ssh-vm", url="https://vm.example.test")
        kube = await call(c, "observability_setup", project=slug, env="kube")
        assert "namespace" in kube["runs"] and "kube" in kube["uptime_probes"]
        vm = await call(c, "observability_setup", project=slug, env="vm")
        assert "SSH tunnel" in vm["runs"]
    prom = yaml.safe_load(
        (root / "deploy/observability/prometheus/kube/prometheus.yml").read_text(encoding="utf-8")
    )
    backend = prom["scrape_configs"][0]
    assert backend["kubernetes_sd_configs"][0]["namespaces"]["names"] == [f"{slug}-kube"]
    assert any(r.get("replacement") == "$1:8000" for r in backend["relabel_configs"])
    uptime = next(j for j in prom["scrape_configs"] if j["job_name"] == "uptime")
    targets = {g["labels"]["env"]: g["targets"] for g in uptime["static_configs"]}
    assert targets["kube"][0] == f"http://public.{slug}-kube.svc:{8090 + 3}/" or targets["kube"][
        0
    ].startswith(f"http://public.{slug}-kube.svc:")
    assert not (root / "deploy/compose.observability.kube.yaml").exists()  # runs in the cluster
    vm_prom = yaml.safe_load(
        (root / "deploy/observability/prometheus/vm/prometheus.yml").read_text(encoding="utf-8")
    )
    vm_targets = {
        g["labels"]["env"]: g["targets"]
        for g in next(j for j in vm_prom["scrape_configs"] if j["job_name"] == "uptime")["static_configs"]
    }
    assert vm_targets["vm"][1] == "https://vm.example.test/healthz"
    assert "staging" not in vm_targets  # this machine's 127.0.0.1 is not reachable from the VM
    with app.db.session() as s:
        p = get_project(s, slug)
        kube_env = envs.get_env(s, p, "kube")
        docs, secret = monitoring.k8s_manifests(
            app.workspace, p, kube_env, {"prometheus": "p", "alertmanager": "a", "grafana": "g"}
        )
        kinds = {(d["kind"], d["metadata"]["name"]) for d in docs}
        assert ("Role", "prometheus-discovery") in kinds and ("Deployment", "blackbox") in kinds
        role = next(d for d in docs if d["kind"] == "Role")
        assert role["rules"][0]["verbs"] == ["get", "list", "watch"]  # read-only
        assert "alertmanager.yml" in secret["am"]
        files = monitoring.ssh_files(app.workspace, p, envs.get_env(s, p, "vm"))
        assert "deploy/compose.observability.vm.yaml" in files
        assert "deploy/observability/prometheus/vm/prometheus.yml" in files
        assert not any("/prometheus/kube/" in f for f in files)


def test_chart_helpers_are_exported() -> None:
    assert "HELM_EXTRA_SERVICES" in dir(containers)


async def test_managed_minio_of_another_data_directory_is_refused(app: App) -> None:
    """A sdlc-forge-minio container with other root credentials is reported, not silently unreachable."""
    from sdlc_forge.core.errors import SDLCError

    user, _ = offsite.minio_credentials(app.vault)

    class Docker:
        def __init__(self, root_user: str) -> None:
            self.root_user = root_user
            self.calls: list[list[str]] = []

        async def run(self, argv: list[str], **_: Any) -> RunResult:
            self.calls.append(argv)
            out = (
                "true\n" if "{{.State.Running}}" in argv else f"PATH=/bin\nMINIO_ROOT_USER={self.root_user}\n"
            )
            return RunResult(
                run_id="x", argv=argv, cwd=".", exit_code=0, stdout=out, stderr="", duration_seconds=0.0
            )

    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Minio Owner", init_git=False))["slug"]
    with app.db.session() as s:
        p = get_project(s, slug)
        theirs = Docker("forgesomeoneelse")
        with pytest.raises(SDLCError, match="another SDLC Forge data directory"):
            await offsite.ensure_minio(app.vault, app.workspace, theirs, p)  # type: ignore[arg-type]
        ours = Docker(user)
        assert await offsite.ensure_minio(app.vault, app.workspace, ours, p) == {  # type: ignore[arg-type]
            "server": offsite.MINIO_NAME,
            "started": False,
        }
        assert not any(c[:2] == ["docker", "run"] for c in ours.calls)


def test_knative_release_follows_the_cluster_version() -> None:
    """Knative refuses to start on a Kubernetes older than its minimum: install picks a release that runs."""
    from sdlc_forge.core.errors import SDLCError
    from sdlc_forge.services import knative

    def version(minor: str) -> str:
        return json.dumps({"serverVersion": {"major": "1", "minor": minor, "gitVersion": f"v1.{minor}.3"}})

    assert knative.server_version(version("34+")) == (1, 34)
    assert knative.release_for((1, 36)) == (knative.KNATIVE_SERVING_VERSION, knative.KOURIER_VERSION)
    assert knative.release_for((1, 35)) == ("1.24.1", "1.24.2")
    assert knative.release_for((1, 34)) == ("1.23.1", "1.23.2")  # Docker Desktop's kind cluster
    with pytest.raises(SDLCError, match=r"1\.34 or newer"):
        knative.release_for((1, 33))
    with pytest.raises(SDLCError, match="Kubernetes version"):
        knative.server_version("{}")
    assert all(
        "knative-v1.23.1/serving" in u or "v1.23.2/kourier" in u
        for u in knative.manifests("1.23.1", "1.23.2")
    )


async def test_k8s_color_frontend_reaches_its_own_backend(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    """Blue-green on k8s: a backend-<color> Service, and "backend" mapped to it in that color's frontend pods
    (the shared backend Service only exists once a color is live, and points at the live color)."""
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Kube Colors", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kube", provider="k8s")
        await call(c, "env_k8s_configure", project=slug, env="kube", context="docker-desktop", check=False)
    applied: list[dict[str, Any]] = []

    async def kubectl(argv: list[str], **kw: Any) -> RunResult:
        if "apply" in argv:
            applied.extend(yaml.safe_load_all(kw["stdin"]))
        out = "10.96.0.42" if "jsonpath={.spec.clusterIP}" in argv else ""
        return RunResult(
            run_id="x", argv=argv, cwd=".", exit_code=0, stdout=out, stderr="", duration_seconds=0.0
        )

    monkeypatch.setattr(app.runner, "run", kubectl)
    svc = {
        "kind": "Service",
        "metadata": {"name": "backend", "labels": {}},
        "spec": {"selector": {"app.kubernetes.io/component": "backend"}, "clusterIP": "10.0.0.1"},
    }
    front: dict[str, Any] = {"metadata": {"name": "frontend-green"}, "spec": {"template": {"spec": {}}}}
    back: dict[str, Any] = {"metadata": {"name": "backend-green"}, "spec": {"template": {"spec": {}}}}
    with app.db.session() as s:
        p = get_project(s, slug)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "kube"))
        assert await k8s_rollouts.own_backend(prov, svc, "green", [back, front]) is None  # type: ignore[arg-type]
    (made,) = applied
    assert made["metadata"]["name"] == "backend-green" and "clusterIP" not in made["spec"]
    assert made["spec"]["selector"] == {"app.kubernetes.io/component": "backend", k8s_rollouts.TRACK: "green"}
    assert front["spec"]["template"]["spec"]["hostAliases"] == [
        {"ip": "10.96.0.42", "hostnames": ["backend"]}
    ]
    assert "hostAliases" not in back["spec"]["template"]["spec"]
    assert svc["metadata"]["name"] == "backend" and svc["spec"]["clusterIP"] == "10.0.0.1"  # not changed


def test_local_images_are_always_pulled_on_docker_desktop() -> None:
    """The kind node caches images by tag: a rebuilt local tag must not run the cached copy."""
    from sdlc_forge.services import k8s

    def docs() -> list[dict[str, Any]]:
        pod = {
            "containers": [{"image": "local/shop-backend:1.0.0"}, {"image": "postgres:17"}],
            "initContainers": [{"image": "local/shop-backend:1.0.0"}],
        }
        return [
            {"kind": "Deployment", "spec": {"template": {"spec": json.loads(json.dumps(pod))}}},
            {"kind": "ConfigMap", "data": {}},
        ]

    desk = k8s.local_pulls(docs(), {"context": "docker-desktop"})
    spec = desk[0]["spec"]["template"]["spec"]
    assert [c.get("imagePullPolicy") for c in spec["containers"]] == ["Always", None]
    assert spec["initContainers"][0]["imagePullPolicy"] == "Always"
    remote = k8s.local_pulls(docs(), {"context": "prod-cluster"})[0]["spec"]["template"]["spec"]
    assert remote["containers"][0]["imagePullPolicy"] == "IfNotPresent"
    assert k8s.pull_policy({"context": "docker-desktop"}) == "Always"
