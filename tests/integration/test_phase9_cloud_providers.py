"""Cloud deploy providers (aws-ecs, azure-aca, gcp-cloudrun) against stubbed CLIs, plus Knative manifests.

``fakecloud.install`` puts ``aws``, ``az``, ``gcloud`` and ``docker`` stand-ins on PATH. The providers run
them through the real runner, so the allowlist, the refused flags and the confirmation rules are exercised
too: a mutating command sent without ``confirmed`` fails the test. The stubs keep the cloud resources in a
state file and answer with the real CLIs' JSON shapes. No accounts, no network.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.core.errors import PolicyError, SDLCError
from sdlc_forge.core.runner import RunResult
from sdlc_forge.services import cloud, containers, knative, providers
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import get_project

from . import fakecloud
from .test_phase3_backend import call, fails

NGINX = """server {
    listen 8080;
    location /api/ {
        proxy_pass http://backend:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Request-ID $request_id;
    }
    location = /healthz { proxy_pass http://backend:8000; }
}
"""

CONFIGS: dict[str, tuple[str, dict[str, Any]]] = {
    "aws-ecs": (
        "env_aws_ecs_configure",
        {
            "region": "eu-west-1",
            "cluster": "app",
            "subnets": ["subnet-0123456789abcdef0"],
            "security_groups": ["sg-0123456789abcdef0"],
            "execution_role_arn": "arn:aws:iam::123456789012:role/ecsTaskExecution",
            "task_role_arn": "arn:aws:iam::123456789012:role/shopTask",
            "db_host": "shop.abc123.eu-west-1.rds.amazonaws.com",
            "backup_bucket": "shop-backups",
        },
    ),
    "azure-aca": (
        "env_azure_aca_configure",
        {
            "resource_group": "shop-staging",
            "environment": "shop-env",
            "registry": "shopacr",
            "identity": "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/shop-staging/"
            "providers/Microsoft.ManagedIdentity/userAssignedIdentities/shop-id",
            "db_host": "shop-db.postgres.database.azure.com",
            "backup_bucket": "shopbackups/dumps",
        },
    ),
    "gcp-cloudrun": (
        "env_gcp_cloudrun_configure",
        {
            "project_id": "shop-prod-123",
            "region": "europe-west1",
            "db_host": "/cloudsql/shop-prod-123:europe-west1:shop-db",
            "backup_bucket": "shop-backups",
            "service_account": "shop-run@shop-prod-123.iam.gserviceaccount.com",
        },
    ),
}


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = fakecloud.install(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(tmp_path / "bin") + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(containers, "surfaces", lambda p: ["backend", "frontend"])

    async def reachable(url: str | None, timeout: float, path: str = "/healthz") -> bool:
        return bool(url)

    monkeypatch.setattr(cloud, "wait_http", reachable)
    return state


def _calls(state: Path, cli: str | None = None) -> list[list[str]]:
    return [c for c in fakecloud.load(state)["calls"] if cli is None or c[0] == cli]


async def _setup(app: App, provider: str, name: str = "Shop") -> str:
    tool, args = CONFIGS[provider]
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name=name, init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="cloud", provider=provider)
        await call(c, "secrets_bootstrap", project=slug, env="cloud")
        front = app.workspace.project_path(slug, "frontend/nginx.conf")
        front.parent.mkdir(parents=True, exist_ok=True)
        front.write_text(NGINX, encoding="utf-8")
        assert f"provider='{provider}'" in await fails(c, tool, project=slug, env="staging", **args)
        out = await call(c, tool, project=slug, env="cloud", **args)
        assert out["check"].get("target", "").startswith(provider), out
    return slug


@pytest.mark.parametrize("provider", ["aws-ecs", "azure-aca", "gcp-cloudrun"])
async def test_cloud_provider_full_contract(app: App, fake: Path, provider: str) -> None:
    slug = await _setup(app, provider)
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "cloud")
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, e)
        assert isinstance(prov, cloud.CloudProvider) and prov.name == provider
        secrets = {k: v for k, v in prov.values("1.0.0").items() if cloud.is_secret(k)}
        password = secrets["POSTGRES_PASSWORD"]

        # ship: tag + push every component to the cloud registry, after a CLI-backed registry login
        shipped = await prov.ship({c: {"image": f"local/{slug}-{c}:1.0.0"} for c in ("backend", "frontend")})
        assert all(v.startswith(f"pushed {prov.registry_host}/{slug}-") for v in shipped.values()), shipped
        pushes = [c for c in _calls(fake, "docker") if c[1] == "push"]
        assert len(pushes) == 2

        first = await prov.up("1.0.0")
        assert first["healthy"], first
        assert not first.get("switched_traffic") and not first.get("switched_task_definitions")
        second = await prov.up("1.1.0")
        assert second["healthy"], second
        broken = await prov.up(fakecloud.BROKEN)
        assert not broken["healthy"] and broken["reason"], broken

        # rollback to a version that ran before: no new migration, just traffic / task definitions
        migrations_before = _migrations(fake, provider)
        back = await prov.up("1.1.0")
        assert back["healthy"], back
        assert back.get("switched_traffic") or back.get("switched_task_definitions"), back
        assert _migrations(fake, provider) == migrations_before

        bad = await prov.up(fakecloud.BAD_MIGRATION)
        assert not bad["healthy"] and "migration" in bad["reason"], bad

        status = await prov.status()
        assert {x["service"] for x in status} >= {"backend", "frontend"}, status
        assert await prov.logs(None, 20)

        backup = await prov.backup()
        dump = app.workspace.root / backup["file"]
        assert dump.read_bytes() == fakecloud.DUMP and backup["bytes"] == len(fakecloud.DUMP)
        restored = await prov.restore(dump)
        assert restored["ok"], restored
        assert not _objects(fake, provider), "objects in the bucket are removed after transfer"

        down = await prov.down(remove_volumes=False)
        assert down["ok"], down

    # secrets never travel on a command line, and every spec file was removed again
    for argv in _calls(fake):
        assert not any(password in a for a in argv), argv
    tmp = app.workspace.project_path(slug, ".sdlc/tmp")
    assert not tmp.exists() or not list(tmp.iterdir())


def _migrations(state: Path, provider: str) -> int:
    calls = _calls(state)
    if provider == "aws-ecs":
        return sum(1 for c in calls if c[1:3] == ["ecs", "run-task"])
    if provider == "azure-aca":
        return sum(1 for c in calls if c[1:4] == ["containerapp", "job", "start"])
    return sum(1 for c in calls if c[1:4] == ["run", "jobs", "execute"])


def _objects(state: Path, provider: str) -> dict[str, Any]:
    st = fakecloud.load(state)
    found: dict[str, Any] = {
        "aws-ecs": st.get("aws", {}).get("s3", {}),
        "azure-aca": st.get("az", {}).get("blobs", {}),
        "gcp-cloudrun": st.get("gcloud", {}).get("objects", {}),
    }[provider]
    return found


async def test_ecs_specs_secrets_and_service_connect(app: App, fake: Path) -> None:
    slug = await _setup(app, "aws-ecs")
    with app.db.session() as s:
        p = get_project(s, slug)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "cloud"))
        await prov.ship({c: {"image": f"local/{slug}-{c}:1.0.0"} for c in ("backend", "frontend")})
        assert (await prov.up("1.0.0"))["healthy"]
    st = fakecloud.load(fake)["aws"]
    assert sorted(st["repos"]) == [f"{slug}-backend", f"{slug}-frontend"]
    secret = st["secrets"][f"sdlc-forge/{slug}/cloud"]
    assert "POSTGRES_PASSWORD" in secret and "DATABASE_URL" in secret
    backend = next(td for td in st["tds"].values() if td["family"].endswith("-backend"))
    container = backend["containerDefinitions"][0]
    env_names = {e["name"] for e in container["environment"]}
    assert "POSTGRES_PASSWORD" not in env_names and "DATABASE_URL" not in env_names
    assert {x["name"] for x in container["secrets"]} >= {"POSTGRES_PASSWORD", "DATABASE_URL"}
    assert container["readonlyRootFilesystem"] and container["user"] == "10001"
    services = st["services"]
    back = next(v for k, v in services.items() if k.endswith("-backend"))["spec"]
    alias = back["serviceConnectConfiguration"]["services"][0]["clientAliases"][0]
    assert alias == {"port": 8000, "dnsName": "backend"}  # the frontend's nginx keeps http://backend:8000
    assert back["deploymentConfiguration"]["deploymentCircuitBreaker"]["enable"]
    logins = fakecloud.load(fake)["docker_logins"]
    assert logins[0][0] == "AWS" and logins[0][1] == "fake-ecr-login-token-0123456789"  # sent on stdin
    assert not any("fake-ecr-login-token" in " ".join(c) for c in _calls(fake))


async def test_aca_and_cloudrun_mount_the_rewritten_nginx_conf(app: App, fake: Path) -> None:
    for provider in ("azure-aca", "gcp-cloudrun"):
        slug = await _setup(app, provider, name=f"Shop {provider[:3]}")
        with app.db.session() as s:
            p = get_project(s, slug)
            prov = providers.get(s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "cloud"))
            assert (await prov.up("1.0.0"))["healthy"]
            names = prov.names()
        st = fakecloud.load(fake)
        if provider == "azure-aca":
            spec = st["az"]["apps"][names["frontend"]]["spec"]
            conf = next(
                x["value"]
                for x in spec["properties"]["configuration"]["secrets"]
                if x["name"] == "nginx-conf"
            )
            assert f"proxy_pass http://{names['backend']}; proxy_set_header Host {names['backend']};" in conf
            back = st["az"]["apps"][names["backend"]]["spec"]["properties"]["configuration"]["ingress"]
            assert back["external"] is False  # only the frontend is public
        else:
            secret = st["gcloud"]["secrets"][f"{names['base']}-nginx-conf"]["versions"][-1]
            assert "proxy_ssl_server_name on;" in secret and "https://" in secret
            assert "$host" not in secret.split("location /api/")[1].split("}")[0]
            backend = st["gcloud"]["services"][names["backend"]]["spec"]
            env = backend["spec"]["template"]["spec"]["containers"][0]["env"]
            pw = next(x for x in env if x["name"] == "POSTGRES_PASSWORD")
            assert pw["valueFrom"]["secretKeyRef"]["key"] == "latest"
            ann = backend["spec"]["template"]["metadata"]["annotations"]
            assert ann["run.googleapis.com/cloudsql-instances"] == "shop-prod-123:europe-west1:shop-db"


@pytest.mark.parametrize("provider", ["aws-ecs", "azure-aca", "gcp-cloudrun"])
async def test_cloud_provider_error_paths(app: App, fake: Path, provider: str) -> None:
    slug = await _setup(app, provider)
    state = fakecloud.load(fake)
    state["logged_out"] = True
    fakecloud.save(fake, state)
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "cloud")
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, e)
        with pytest.raises(SDLCError, match=r"logged in|login|account"):
            await prov.check()
        state = fakecloud.load(fake)
        state["logged_out"] = False
        state["fail"] = {
            "aws s3 cp": "fatal error: Access Denied",
            "az storage blob": "AuthorizationPermissionMismatch",
            "gcloud storage cp": "AccessDeniedException: 403",
        }
        fakecloud.save(fake, state)
        with pytest.raises(SDLCError, match="downloading the backup failed"):
            await prov.backup()
        # no backup bucket configured
        cfg = dict(e.config[provider])
        e.config = {**e.config, provider: {**cfg, "backup_bucket": None}}
        with pytest.raises(SDLCError, match="backup_bucket"):
            await prov.backup()
    async with Client(app.server) as c:
        tool, args = CONFIGS[provider]
        bad = {**args, "db_host": "db;rm -rf /"}
        assert "db_host" in await fails(c, tool, project=slug, env="cloud", **bad)
    # not configured at all
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "cloud")
        e.config = {}
        with pytest.raises(SDLCError, match="not configured"):
            await providers.get(s, app.vault, app.workspace, app.runner, p, e).check()


def test_cloud_configs_are_validated() -> None:
    from sdlc_forge.services import aws_ecs, azure_aca, gcp_cloudrun

    base = {k: v for k, v in CONFIGS["aws-ecs"][1].items()}
    ok = aws_ecs.validate(
        **base,
        target_groups=None,
        service_connect_namespace=None,
        assign_public_ip=False,
        cpu=256,
        memory=512,
        desired_count=1,
    )
    assert ok["subnets"] == ["subnet-0123456789abcdef0"]
    for override in (
        {"subnets": ["subnet-x & calc"]},
        {"region": "--endpoint-url"},
        {"cluster": "a b"},
        {"execution_role_arn": "arn:aws:iam::1:role/x"},
    ):
        with pytest.raises(SDLCError):
            aws_ecs.validate(
                **{**base, **override},
                target_groups=None,
                service_connect_namespace=None,
                assign_public_ip=False,
                cpu=256,
                memory=512,
                desired_count=1,
            )
    with pytest.raises(SDLCError, match="Fargate"):
        aws_ecs.validate(
            **base,
            target_groups=None,
            service_connect_namespace=None,
            assign_public_ip=False,
            cpu=256,
            memory=4096,
            desired_count=1,
        )
    aca = {k: v for k, v in CONFIGS["azure-aca"][1].items()}
    with pytest.raises(SDLCError, match="size"):
        azure_aca.validate(**aca, subscription=None, cpu=0.5, memory="4Gi", min_replicas=0, max_replicas=1)
    with pytest.raises(SDLCError, match="identity"):
        azure_aca.validate(
            **{**aca, "identity": "my-id"},
            subscription=None,
            cpu=0.5,
            memory="1Gi",
            min_replicas=0,
            max_replicas=1,
        )
    gcp = {k: v for k, v in CONFIGS["gcp-cloudrun"][1].items()}
    with pytest.raises(SDLCError, match="project_id"):
        gcp_cloudrun.validate(
            **{**gcp, "project_id": "Bad Project"},
            repository="r",
            vpc_connector=None,
            allow_unauthenticated=True,
            cpu="1",
            memory="512Mi",
            min_instances=0,
            max_instances=2,
        )


def test_runner_refuses_dangerous_cloud_cli_usage(app: App, fake: Path) -> None:
    for argv in (
        ["aws", "ecs", "list-services", "--debug"],
        ["aws", "s3", "ls", "--endpoint-url", "http://evil.example"],
        ["aws", "iam", "create-user", "--user-name", "x"],
        ["aws", "secretsmanager", "get-secret-value", "--secret-id", "x"],
        ["aws", "ecs", "execute-command", "--cluster", "c"],
        ["az", "account", "get-access-token"],
        ["az", "login"],
        ["az", "containerapp", "list", "--debug"],
        ["gcloud", "auth", "print-access-token"],
        ["gcloud", "secrets", "versions", "access", "latest", "--secret", "x"],
        ["gcloud", "run", "services", "list", "--log-http"],
        ["gcloud", "run", "services", "list", "--impersonate-service-account=a@b"],
    ):
        with pytest.raises(PolicyError):
            app.runner.check(argv)
    for argv, confirm in (
        (["aws", "ecs", "update-service", "--cluster", "c", "--service", "s"], True),
        (["aws", "ecs", "describe-services", "--cluster", "c", "--services", "s"], False),
        (["az", "containerapp", "revision", "list", "--name", "a"], False),
        (["az", "containerapp", "ingress", "traffic", "set", "--name", "a"], True),
        (["gcloud", "run", "services", "describe", "s"], False),
        (["gcloud", "run", "services", "replace", "x.yaml"], True),
        (["gcloud", "--project", "p", "run", "jobs", "execute", "j"], True),
    ):
        assert app.runner.check(argv)[1] is confirm, argv


async def test_cloud_mutations_need_confirmation(app: App, fake: Path) -> None:
    with pytest.raises(PolicyError, match="confirmation"):
        await app.runner.run(
            ["aws", "ecs", "delete-service", "--cluster", "app", "--service", "s"], cwd=app.workspace.root
        )
    assert not _calls(fake)  # refused before anything ran


async def test_ecr_login_token_never_reaches_the_log(app: App, fake: Path) -> None:
    res = await app.runner.run(
        ["aws", "ecr", "get-login-password"], cwd=app.workspace.root, secret_output=True
    )
    assert res.stdout == "fake-ecr-login-token-0123456789"
    assert "fake-ecr-login-token" not in Path(str(res.log_path)).read_text(encoding="utf-8")


# ---- knative ---------------------------------------------------------------------------------------------


async def test_knative_manifests_and_traffic_switch(
    app: App, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # kubectl itself is faked below; the allow-list check only needs one on PATH (CI images have none).
    # A .cmd stub would not do on Windows: the runner (rightly) refuses shell-unsafe arguments for .cmd files.
    if shutil.which("kubectl") is None:
        if sys.platform == "win32":
            pytest.skip("kubectl is not installed")
        stub = tmp_path / "kubectl-bin" / "kubectl"
        stub.parent.mkdir()
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        monkeypatch.setenv("PATH", str(stub.parent) + os.pathsep + os.environ.get("PATH", ""))
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Kn Demo", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kn", provider="knative")
        await call(c, "secrets_bootstrap", project=slug, env="kn")
        assert "min_scale" in await fails(
            c, "env_knative_configure", project=slug, env="kn", min_scale=5, max_scale=2, check=False
        )
        gate = await call(c, "env_knative_configure", project=slug, env="kn", install=True, check=False)
        assert gate["status"] == "confirmation_required"
        releases = gate["plan"]["releases"]
        assert [r["kubernetes_min"] for r in releases] == ["1.35", "1.34"]  # one release per cluster range
        assert all(u.startswith("https://github.com/knative") for r in releases for u in r["manifests"])
        out = await call(c, "env_knative_configure", project=slug, env="kn", public_port=8199, check=False)
        assert out["knative"]["expose"] == "port-forward" and out["knative"]["min_scale"] == 0
    monkeypatch.setattr(containers, "surfaces", lambda p: ["backend", "frontend"])
    front = app.workspace.project_path(slug, "frontend/nginx.conf")
    front.parent.mkdir(parents=True, exist_ok=True)
    front.write_text(NGINX, encoding="utf-8")
    with app.db.session() as s:
        p = get_project(s, slug)
        e = envs.get_env(s, p, "kn")
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, e)
        assert isinstance(prov, knative.KnativeProvider)
        cfg = prov.cfg
        conf = prov._nginx_conf()
        assert conf is not None
        host = f"backend.{slug}-kn.svc.cluster.local"
        assert f"proxy_pass http://{host}; proxy_set_header Host {host};" in conf and "$host" not in conf
        values = {
            "POSTGRES_USER": "u",
            "POSTGRES_DB": "u",
            "POSTGRES_PASSWORD": "pw-1",
            "SECRET_KEY": "sk",
            "REGISTRY": "local",
        }
        docs = knative.base_manifests(p, e, cfg, "1.0.0", values, "migrate-1", conf)
        kinds = [(d["kind"], d["metadata"]["name"]) for d in docs]
        assert (
            ("Job", "migrate-1") in kinds
            and ("Service", "db") in kinds
            and ("Deployment", "backend") not in kinds
        )
        assert ("ConfigMap", "frontend-nginx") in kinds
        svc = knative.service_manifest(
            p,
            cfg,
            "frontend",
            "frontend-v1-0-0-abc",
            "local/x-frontend:1.0.0",
            "abc",
            "1.0.0",
            nginx_conf=True,
        )
        tmpl = svc["spec"]["template"]
        assert (
            svc["apiVersion"] == "serving.knative.dev/v1"
            and tmpl["metadata"]["name"] == "frontend-v1-0-0-abc"
        )
        assert svc["spec"]["traffic"] == [{"revisionName": "frontend-v1-0-0-abc", "percent": 100}]
        assert tmpl["metadata"]["annotations"]["autoscaling.knative.dev/min-scale"] == "0"
        mounts = tmpl["spec"]["containers"][0]["volumeMounts"]
        assert {"name": "nginx", "mountPath": "/etc/nginx/conf.d", "readOnly": True} in mounts

        seen: list[list[str]] = []

        async def kubectl(argv: list[str], **kw: Any) -> RunResult:
            seen.append(list(argv))
            app.runner.check(argv)  # the real policy
            if "patch" in argv or "apply" in argv:
                assert kw.get("confirmed"), argv
            out = ""
            if "version" in argv:
                out = json.dumps({"serverVersion": {"gitVersion": "v1.34.3"}})
            elif "crd" in argv:
                out = "customresourcedefinition.apiextensions.k8s.io/services.serving.knative.dev"
            elif "config-domain" in argv:
                out = json.dumps({"127.0.0.1.sslip.io": "", "_example": "docs"})
            elif "revision" in argv:
                out = "True|"
            return RunResult(
                run_id="x", argv=list(argv), cwd=".", exit_code=0, stdout=out, stderr="", duration_seconds=0
            )

        class Procs:
            procs: ClassVar[dict[str, Any]] = {}

            def start(self, *a: Any, **k: Any) -> None:
                seen.append(["port-forward", *a[1]])

        monkeypatch.setattr(app.runner, "run", kubectl)
        monkeypatch.setattr(knative.KnativeProvider, "procs", Procs())

        async def reachable(url: str | None, timeout: float, path: str = "/healthz") -> bool:
            return True

        monkeypatch.setattr(cloud, "wait_http", reachable)
        result = await prov.up("1.0.0")
        assert result["healthy"] and result["switched_traffic"], result
        assert e.url == f"http://frontend.{slug}-kn.127.0.0.1.sslip.io:8199"
        assert not any("apply" in a for a in seen)  # the revisions exist: traffic only, no migration Job
        patches = [a for a in seen if "patch" in a]
        assert [a[a.index("patch") + 2] for a in patches] == ["backend", "frontend"]
        forward = next(a for a in seen if a[0] == "port-forward")
        assert "svc/kourier" in forward and "8199:80" in forward
        assert all(a[:3] == ["kubectl", "--context", "docker-desktop"] for a in seen if a[0] == "kubectl")


def test_frontend_proxy_conf_without_a_frontend(app: App, tmp_path: Path) -> None:
    class P:
        slug = "nope"

    assert cloud.frontend_proxy_conf(app.workspace, P(), "http://x", "x") is None
    assert cloud.revision_suffix("1.2.0-rc.1", "abcdef") == "v1-2-0-rc-1-abcdef"
    with pytest.raises(SDLCError):
        cloud.db_host("$(id)")
