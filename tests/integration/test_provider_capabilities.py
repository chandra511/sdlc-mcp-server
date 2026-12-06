"""What each deploy provider carries out, across features that were built side by side: the deploy strategies
(compose, ssh-vm, k8s) and monitoring next to remote environments, against the knative and cloud providers.

* the strategies a provider reports are the ones its deploy really performs (``cd_strategy_set`` and the
  deployment record both read them from the provider class);
* monitoring runs next to knative environments like k8s ones, and is refused on the managed cloud platforms
  with a pointer to their own monitoring;
* ``observability_setup`` finds the metrics module of every backend pack (Express keeps it in TypeScript).
"""

from __future__ import annotations

import yaml
from mcp import Client

from sdlc_forge.app import App
from sdlc_forge.services import environments as envs
from sdlc_forge.services import knative, monitoring, packs, providers
from sdlc_forge.services.common import get_project

from .test_phase3_backend import _design, call, fails

EXPECTED = {
    "compose": ("recreate", "blue-green", "canary"),
    "ssh-vm": ("recreate", "blue-green", "canary"),
    "k8s": ("rolling", "blue-green", "canary"),
    "knative": ("blue-green",),
    "aws-ecs": ("rolling",),
    "azure-aca": ("blue-green",),
    "gcp-cloudrun": ("blue-green",),
}


async def test_strategy_support_comes_from_the_provider(app: App) -> None:
    assert set(EXPECTED) == set(providers.PROVIDERS)
    for name, strategies in EXPECTED.items():
        assert providers.provider_class(name).strategies == strategies, name
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Strategies", init_git=False))["slug"]
        await call(c, "env_create", project=slug, name="kn", provider="knative")
        await call(c, "env_knative_configure", project=slug, env="kn", check=False)
        out = await call(c, "cd_strategy_set", project=slug, env="kn", strategy="canary")
        assert out["carried_out"] is False and "falls back to blue-green" in out["note"]
        await call(c, "env_create", project=slug, name="ecs", provider="aws-ecs")
        assert (await call(c, "cd_strategy_set", project=slug, env="ecs", strategy="rolling"))["carried_out"]
        assert not (await call(c, "cd_strategy_set", project=slug, env="ecs", strategy="canary"))[
            "carried_out"
        ]
    with app.db.session() as s:
        p = get_project(s, slug)
        prov = providers.get(s, app.vault, app.workspace, app.runner, p, envs.get_env(s, p, "kn"))
        assert isinstance(prov, knative.KnativeProvider)
        # a Knative deploy is a revision + traffic switch: never the k8s canary/rolling Deployments
        assert prov.effective_strategy("canary") == "blue-green" and prov.strategy == "blue-green"


async def test_monitoring_next_to_knative_and_refused_on_cloud(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _design(c)
        root = app.workspace.project_dir(slug)
        (root / "backend/app/core").mkdir(parents=True, exist_ok=True)
        (root / "backend/app/core/metrics.py").write_text("# stub\n", encoding="utf-8")
        await call(c, "env_create", project=slug, name="kn", provider="knative")
        await call(c, "env_knative_configure", project=slug, env="kn", check=False)
        out = await call(c, "observability_setup", project=slug, env="kn")
        assert "Knative" in out["runs"] and "kn" in out["uptime_probes"]
        await call(c, "env_create", project=slug, name="run", provider="gcp-cloudrun")
        assert "Cloud Monitoring" in await fails(c, "observability_setup", project=slug, env="run")
        assert "Cloud Monitoring" in await fails(c, "observability_up", project=slug, env="run")
        await call(c, "env_create", project=slug, name="ecs", provider="aws-ecs")
        assert "CloudWatch" in await fails(c, "observability_setup", project=slug, env="ecs")
    with app.db.session() as s:
        p = get_project(s, slug)
        kn = envs.get_env(s, p, "kn")
        ns = monitoring.kube_cfg(kn)["namespace"]
        docs, _secret = monitoring.k8s_manifests(
            app.workspace, p, kn, {"prometheus": "p", "alertmanager": "a", "grafana": "g"}
        )
    assert ns and {d["metadata"].get("namespace") for d in docs} == {ns}
    prom = yaml.safe_load((root / "deploy/observability/prometheus/kn/prometheus.yml").read_text("utf-8"))
    backend = prom["scrape_configs"][0]
    assert backend["kubernetes_sd_configs"][0]["namespaces"]["names"] == [ns]
    uptime = next(j for j in prom["scrape_configs"] if j["job_name"] == "uptime")
    targets = {g["labels"]["env"]: g["targets"] for g in uptime["static_configs"]}
    assert targets["kn"][0] in (
        f"http://frontend.{ns}.svc.cluster.local/",
        f"http://backend.{ns}.svc.cluster.local/",
    )
    assert not (root / "deploy/compose.observability.kn.yaml").exists()  # runs in the cluster


def test_every_backend_pack_names_its_metrics_module() -> None:
    from sdlc_forge.services.packs import django, express, fastapi

    for module, framework in ((fastapi, "fastapi"), (django, "django"), (express, "express")):
        generated = {entry[1] for entry in module.STATIC}
        assert packs.pack_for_framework(framework).metrics_rel in generated, framework
    assert packs.pack_for_framework("express").metrics_rel == "src/core/metrics.ts"
