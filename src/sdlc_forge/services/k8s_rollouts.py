"""Rollout strategies of the ``k8s`` provider beyond the default rolling update: blue-green, canary and Helm.

All three reuse the plain manifests of :func:`sdlc_forge.services.k8s.manifests` and change only the app
Deployments and the two Services in front of them (``backend`` for the frontend's ``/api`` proxy, ``public``
for users). A label ``sdlc-forge/track`` tells the copies apart:

blue-green
    Deployments ``backend-blue``/``backend-green`` (and the frontends). The migration Job runs, the idle color
    is rolled out and probed through the API server's pod proxy (``/healthz``, ``/readyz``; the frontend's
    ``/``), then both Services switch their selector to the idle color in one ``kubectl apply``. The old
    color keeps running for an instant switch back. Migrations must be backward compatible.

canary
    The first deploy creates ``*-stable`` Deployments. Later deploys add ``*-canary`` Deployments with the new
    version next to them; the Services select by component only, so the canary gets a share of the traffic
    equal to its share of the replicas (``weight`` percent, default 20: 1 canary pod per 4 stable pods,
    at least 1). After the smoke test, :func:`canary_finalize` sends probe traffic to the canary pods,
    reads their own ``/metrics`` through the pod proxy and checks the 5xx ratio (``max_error_ratio``, default
    5%) and restarts; then it promotes (the stable Deployments roll to the new version, the canary is
    deleted) or the deploy fails and the canary is deleted (stable was never touched).

Helm (``renderer="helm"``)
    The database (StatefulSet, ConfigMap, Secret) is applied with kubectl as before; the application is the
    generated chart (``k8s_manifests_generate``) installed with ``helm upgrade --install`` and Helm's own
    rollback on failure (``--atomic``, ``--rollback-on-failure`` in Helm 4). Automatic rollback after a
    failed smoke test is ``helm rollback`` to the revision that ran the previous version."""

from __future__ import annotations

import asyncio
import copy
import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import yaml

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import containers

if TYPE_CHECKING:
    from sdlc_forge.services.k8s import K8sProvider

TRACK = "sdlc-forge/track"
COLOR = "app.kubernetes.io/component"
APP_PORTS = {"backend": 8000, "frontend": 8080}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def comps(p: K8sProvider) -> list[str]:
    return ["backend", "frontend"] if "frontend" in containers.surfaces(p.project) else ["backend"]


def split(docs: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """(namespace + config + database + job, app Deployments by component, app Services by name)."""
    deployments = {d["metadata"]["name"]: d for d in docs if d["kind"] == "Deployment"}
    services = {
        d["metadata"]["name"]: d
        for d in docs
        if d["kind"] == "Service" and d["metadata"]["name"] in ("backend", "public")
    }
    base = [
        d
        for d in docs
        if d["kind"] != "Deployment" and not (d["kind"] == "Service" and d["metadata"]["name"] in services)
    ]
    return base, deployments, services


def tracked(dep: dict[str, Any], track: str, replicas: int | None = None) -> dict[str, Any]:
    """A copy of an app Deployment named ``<component>-<track>`` whose pods carry the track label."""
    d = copy.deepcopy(dep)
    comp = d["metadata"]["name"]
    d["metadata"]["name"] = f"{comp}-{track}"
    d["metadata"]["labels"][TRACK] = track
    d["spec"]["selector"]["matchLabels"][TRACK] = track
    d["spec"]["template"]["metadata"]["labels"][TRACK] = track
    if replicas is not None:
        d["spec"]["replicas"] = replicas
    return d


def selecting(svc: dict[str, Any], track: str | None) -> dict[str, Any]:
    s = copy.deepcopy(svc)
    if track:
        s["spec"]["selector"][TRACK] = track
    return s


def dump(docs: list[dict[str, Any]]) -> bytes:
    text: str = yaml.safe_dump_all(docs, sort_keys=False, width=1000)
    return text.encode()


def _tail(res: Any) -> list[str]:
    text: str = res.stdout + res.stderr
    return text.strip().splitlines()[-15:]


async def apply(p: K8sProvider, docs: list[dict[str, Any]], what: str) -> dict[str, Any] | None:
    """kubectl apply on stdin; None when it worked, else an unhealthy result."""
    res = await p.kubectl("apply", "-f", "-", stdin=dump(docs), timeout=300, confirmed=True)
    if res.ok:
        return None
    return {"healthy": False, "reason": f"applying {what} failed", "output_tail": _tail(res)}


async def prepare(p: K8sProvider, version: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], str]:
    """Render and record the manifests, apply namespace and Secret. Returns (failure or None, docs, job)."""
    from sdlc_forge.services import k8s

    await p.check()
    values = p._values(version)
    job = k8s._job_name(version)
    docs = k8s.manifests(p.project, p.env, p.cfg, version, values, job)
    out_dir = p.workspace.project_path(p.project.slug, f"deploy/k8s/{p.env.name}")
    out_dir.mkdir(parents=True, exist_ok=True)
    p.workspace.write_text(
        out_dir / "manifests.yaml",
        f"# Generated by SDLC Forge for {p.env.name} {version} (secrets are applied separately).\n"
        + yaml.safe_dump_all(docs, sort_keys=False, width=1000),
    )
    for part, what in ((dump([docs[0]]), "the namespace"), (p._secret(values), "the secret")):
        res = await p.kubectl("apply", "-f", "-", stdin=part, confirmed=True)
        if not res.ok:
            return {"healthy": False, "reason": f"applying {what} failed", "output_tail": _tail(res)}, [], job
    return None, docs, job


async def migrate(p: K8sProvider, base: list[dict[str, Any]], job: str) -> dict[str, Any] | None:
    failed = await apply(p, base, "the database and migration job")
    if failed:
        return failed
    mig = await p.kubectl(
        "wait", *p._ns(), "--for=condition=complete", f"job/{job}", "--timeout=300s", timeout=330
    )
    if mig.ok:
        return None
    logs = await p.kubectl("logs", *p._ns(), f"job/{job}", "--tail=30", timeout=60)
    return {
        "healthy": False,
        "reason": "migration job failed",
        "output_tail": _tail(logs) or _tail(mig),
        "services": await p.status(),
    }


async def rollout(p: K8sProvider, names: list[str]) -> dict[str, Any] | None:
    for name in names:
        ro = await p.kubectl(
            "rollout", "status", *p._ns(), f"deployment/{name}", "--timeout=240s", timeout=270
        )
        if not ro.ok:
            return {
                "healthy": False,
                "reason": f"{name} rollout did not finish",
                "output_tail": _tail(ro),
                "services": await p.status(),
            }
    return None


async def delete_deployments(p: K8sProvider, names: list[str]) -> None:
    if names:
        await p.kubectl(
            "delete", "deployment", *p._ns(), *names, "--ignore-not-found", "--wait=false", confirmed=True
        )


async def existing(p: K8sProvider) -> dict[str, int]:
    """App Deployments in the namespace -> ready replicas."""
    res = await p.kubectl(
        "get",
        "deployments",
        *p._ns(),
        "-o",
        r"jsonpath={range .items[*]}{.metadata.name}={.status.readyReplicas}{'\n'}{end}",
        timeout=60,
    )
    out: dict[str, int] = {}
    for line in res.stdout.splitlines() if res.ok else []:
        name, _, ready = line.partition("=")
        if name:
            out[name] = int(ready) if ready.isdigit() else 0
    return out


async def pods_of(p: K8sProvider, comp: str, track: str) -> list[str]:
    res = await p.kubectl(
        "get",
        "pods",
        *p._ns(),
        "-l",
        f"{COLOR}={comp},{TRACK}={track}",
        "--field-selector=status.phase=Running",
        "-o",
        "jsonpath={.items[*].metadata.name}",
        timeout=60,
    )
    return res.stdout.split() if res.ok else []


async def pod_get(p: K8sProvider, pod: str, port: int, path: str) -> tuple[bool, str]:
    """GET a path of a pod through the API server's pod proxy (no port-forward, no public exposure)."""
    ns = p.cfg["namespace"]
    res = await p.kubectl(
        "get", "--raw", f"/api/v1/namespaces/{ns}/pods/{pod}:{port}/proxy{path}", timeout=30
    )
    return res.ok, res.stdout


async def probe(p: K8sProvider, track: str) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    for comp in comps(p):
        pods = await pods_of(p, comp, track)
        if not pods:
            checks[f"{comp}: running pods"] = False
        paths = ("/healthz", "/readyz") if comp == "backend" else ("/",)
        for pod in pods:
            for path in paths:
                checks[f"{pod}{path}"] = (await pod_get(p, pod, APP_PORTS[comp], path))[0]
    return {"ok": bool(checks) and all(checks.values()), "checks": checks}


async def finish(p: K8sProvider, extra: dict[str, Any]) -> dict[str, Any]:
    public = await p._expose()
    healthy = await p._wait_public(90)
    return {
        "healthy": healthy,
        "services": await p.status(),
        "public": public,
        **extra,
        **({} if healthy else {"reason": f"{p.env.url} did not answer /healthz"}),
    }


def _save(p: K8sProvider, key: str, st: dict[str, Any]) -> None:
    p.env.config = {**(p.env.config or {}), key: st}


# ---- blue-green -------------------------------------------------------------------------------------------


def other(color: str | None) -> str:
    return "green" if color == "blue" else "blue"


async def bluegreen_up(p: K8sProvider, version: str) -> dict[str, Any]:
    st = dict((p.env.config or {}).get("bluegreen") or {})
    live = st.get("live")
    failed, docs, job = await prepare(p, version)
    if failed:
        return failed
    base, deployments, services = split(docs)
    have = await existing(p)
    for color in [c for c in (live, other(live)) if c]:
        names = [f"{c}-{color}" for c in comps(p)]
        if st.get(color) == version and all(have.get(n, 0) > 0 for n in names):
            if color != live and not (await probe(p, color))["ok"]:
                continue
            failed = await apply(p, [selecting(s, color) for s in services.values()], "the services")
            if failed:
                return failed
            switched = "already live" if color == live else f"{live} -> {color}"
            st.update(live=color, previous=live if color != live else st.get("previous"), switched_at=_now())
            _save(p, "bluegreen", st)
            return await finish(p, {"bluegreen": {**st, "switched": switched}})
    idle = other(live) if live else "blue"
    failed = await migrate(p, base, job)
    if failed:
        return failed
    names = [f"{c}-{idle}" for c in comps(p)]
    reps = int(p.cfg["replicas"])
    colored = [tracked(deployments[c], idle, reps) for c in comps(p)]
    if "frontend" in comps(p) and "backend" in services:
        failed = await own_backend(p, services["backend"], idle, colored)
        if failed:
            return failed
    failed = await apply(p, colored, f"the {idle} color")
    failed = failed or await rollout(p, names)
    checks = {"ok": False} if failed else await probe(p, idle)
    if failed or not checks["ok"]:
        logs = await p.logs(None, 30)
        await delete_deployments(p, names)  # it never took traffic
        st[idle] = None
        _save(p, "bluegreen", st)
        return {
            **(failed or {"healthy": False, "reason": f"{idle} did not answer its health checks"}),
            "output_tail": logs[-30:],
            "bluegreen": {"idle": idle, "probe": checks.get("checks"), "live": live},
        }
    failed = await apply(p, [selecting(s, idle) for s in services.values()], "the services")
    if failed:
        return failed
    st.update({idle: version, "live": idle, "previous": live, "switched_at": _now()})
    _save(p, "bluegreen", st)
    # Deployments of other layouts (rolling, canary) are replaced by the colors now
    await delete_deployments(p, [n for n in have if n in (*comps(p), *_tracks(p, ("stable", "canary")))])
    return await finish(p, {"bluegreen": {**st, "switched": f"{live or '-'} -> {idle}", "kept": live}})


async def own_backend(
    p: K8sProvider, backend_svc: dict[str, Any], color: str, colored: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """A color's frontend talks to the same color's backend, before and after the switch (as on compose):
    a ``backend-<color>`` Service, and the name ``backend`` mapped to its cluster IP in the color's
    frontend pods (the frontend images call http://backend:8000, and the shared ``backend`` Service only
    exists, pointing at the live color, once a color has passed its checks)."""
    svc = selecting(backend_svc, color)
    svc["metadata"] = {**svc["metadata"], "name": f"backend-{color}"}
    svc["spec"].pop("clusterIP", None)
    failed = await apply(p, [svc], f"the {color} backend service")
    if failed:
        return failed
    res = await p.kubectl(
        "get", "service", *p._ns(), f"backend-{color}", "-o", "jsonpath={.spec.clusterIP}", timeout=60
    )
    ip = res.stdout.strip() if res.ok else ""
    if not ip:
        return {"healthy": False, "reason": f"the {color} backend service has no cluster IP", **_brief(res)}
    for dep in colored:
        if dep["metadata"]["name"] == f"frontend-{color}":
            dep["spec"]["template"]["spec"]["hostAliases"] = [{"ip": ip, "hostnames": ["backend"]}]
    return None


def _brief(res: Any) -> dict[str, Any]:
    return {} if res.ok else {"output_tail": _tail(res)}


def _tracks(p: K8sProvider, tracks: tuple[str, ...]) -> list[str]:
    return [f"{c}-{t}" for c in comps(p) for t in tracks]


# ---- canary ------------------------------------------------------------------------------------------


def canary_settings(p: K8sProvider) -> dict[str, Any]:
    cfg = dict((p.env.config or {}).get("canary_settings") or {})
    return {"weight": int(cfg.get("weight", 20)), "max_error_ratio": float(cfg.get("max_error_ratio", 0.05))}


def canary_replicas(stable: int, weight: int) -> int:
    """Canary pods for a traffic share of ``weight`` percent next to ``stable`` pods (at least one)."""
    return max(1, round(stable * weight / (100 - weight)))


async def canary_up(p: K8sProvider, version: str) -> dict[str, Any]:
    st = dict((p.env.config or {}).get("canary") or {})
    failed, docs, job = await prepare(p, version)
    if failed:
        return failed
    base, deployments, services = split(docs)
    have = await existing(p)
    stable_names = [f"{c}-stable" for c in comps(p)]
    reps = int(p.cfg["replicas"])
    if not all(have.get(n, 0) > 0 for n in stable_names) or st.get("stable") is None:
        # first canary deploy: nothing to compare with, so the new version becomes the stable track
        failed = await migrate(p, base, job)
        failed = failed or await apply(
            p,
            [tracked(deployments[c], "stable", reps) for c in comps(p)]
            + [selecting(s, None) for s in services.values()],
            "the stable track",
        )
        failed = failed or await rollout(p, stable_names)
        if failed:
            return failed
        others = (*comps(p), *_tracks(p, ("blue", "green", "canary")))
        await delete_deployments(p, [n for n in have if n in others])
        st = {"stable": version, "canary": None, "phase": "stable", "at": _now()}
        _save(p, "canary", st)
        return await finish(
            p, {"canary": {**st, "note": "first canary deploy: this version is the stable track"}}
        )
    if st.get("stable") == version:
        await delete_deployments(p, _tracks(p, ("canary",)))
        st.update(canary=None, phase="stable")
        _save(p, "canary", st)
        return await finish(p, {"canary": {**st, "note": "already the stable version"}})
    settings = canary_settings(p)
    n = canary_replicas(reps, settings["weight"])
    failed = await migrate(p, base, job)
    canary_names = [f"{c}-canary" for c in comps(p)]
    failed = failed or await apply(
        p,
        [tracked(deployments[c], "canary", n) for c in comps(p)]
        + [selecting(s, None) for s in services.values()],
        "the canary",
    )
    failed = failed or await rollout(p, canary_names)
    checks = {"ok": False} if failed else await probe(p, "canary")
    if failed or not checks["ok"]:
        logs = await p.logs(None, 30)
        await delete_deployments(p, canary_names)
        return {
            **(failed or {"healthy": False, "reason": "the canary did not answer its health checks"}),
            "output_tail": logs[-30:],
            "canary": {"version": version, "stable": st.get("stable"), "probe": checks.get("checks")},
        }
    st.update(canary=version, phase="canary", replicas={"stable": reps, "canary": n}, at=_now())
    _save(p, "canary", st)
    share = round(100 * n / (n + reps))
    return {
        "healthy": True,
        "services": await p.status(),
        "canary": {**st, "traffic_share_percent": share},
    }


_SAMPLE = re.compile(r"^http_requests_total\{([^}]*)\}\s+([0-9.eE+-]+)$", re.M)


def error_ratio(metrics_text: str) -> tuple[float, float]:
    """(all requests, 5xx requests) from a Prometheus text exposition of http_requests_total."""
    total = bad = 0.0
    for labels, value in _SAMPLE.findall(metrics_text):
        n = float(value)
        total += n
        if re.search(r'status="5\d\d"', labels):
            bad += n
    return total, bad


async def canary_finalize(p: K8sProvider, version: str) -> dict[str, Any]:
    st = dict((p.env.config or {}).get("canary") or {})
    if st.get("phase") != "canary" or st.get("canary") != version:
        return {"ok": True, "skipped": True}
    settings = canary_settings(p)
    pods = await pods_of(p, "backend", "canary")
    # probe traffic straight to the canary pods, then judge them by their own metrics
    for _ in range(5):
        for pod in pods:
            for path in ("/healthz", "/readyz"):
                await pod_get(p, pod, 8000, path)
        await asyncio.sleep(1)
    total = bad = 0.0
    for pod in pods:
        ok, text = await pod_get(p, pod, 8000, "/metrics")
        if ok:
            t, b = error_ratio(text)
            total, bad = total + t, bad + b
    restarts = sum(x["restarts"] for x in await p.status() if x["pod"].split("-")[-3:-2] == ["canary"])
    ratio = bad / total if total else 1.0
    analysis = {
        "pods": pods,
        "requests": int(total),
        "errors_5xx": int(bad),
        "error_ratio": round(ratio, 4),
        "max_error_ratio": settings["max_error_ratio"],
        "restarts": restarts,
    }
    if not pods or total == 0 or ratio > settings["max_error_ratio"] or restarts > 0:
        return {"ok": False, "reason": "canary analysis failed", "analysis": analysis}
    # promote: the stable track rolls to the new version, then the canary goes away
    failed, docs, _ = await prepare(p, version)
    if failed:
        return {"ok": False, "reason": failed.get("reason"), "analysis": analysis}
    _, deployments, _ = split(docs)
    stable_names = [f"{c}-stable" for c in comps(p)]
    reps = int(p.cfg["replicas"])
    failed = await apply(p, [tracked(deployments[c], "stable", reps) for c in comps(p)], "the stable track")
    failed = failed or await rollout(p, stable_names)
    if failed:
        return {"ok": False, "reason": failed["reason"], "analysis": analysis}
    await delete_deployments(p, _tracks(p, ("canary",)))
    st.update(stable=version, canary=None, phase="stable", promoted_at=_now())
    _save(p, "canary", st)
    done = await finish(p, {})
    return {"ok": done["healthy"], "analysis": analysis, "promoted": version}


async def canary_abort(p: K8sProvider, version: str) -> dict[str, Any]:
    """Automatic rollback: delete the canary; the stable track (``version``) never changed."""
    st = dict((p.env.config or {}).get("canary") or {})
    if st.get("stable") != version:
        return await p.rolling_up(version)  # not a canary situation: redeploy that version plainly
    await delete_deployments(p, _tracks(p, ("canary",)))
    st.update(canary=None, phase="stable", aborted_at=_now())
    _save(p, "canary", st)
    return await finish(p, {"canary": {**st, "note": "canary removed; stable untouched"}})


# ---- Helm --------------------------------------------------------------------------------------------


def release(p: K8sProvider) -> str:
    return str(p.cfg.get("release") or p.project.slug)[:53]


async def helm(p: K8sProvider, *args: str, timeout: float = 600, confirmed: bool = False) -> Any:
    return await p.runner.run(
        ["helm", *args, "--kube-context", p.cfg["context"], "--namespace", p.cfg["namespace"]],
        cwd=p.workspace.project_dir(p.project.slug),
        timeout=timeout,
        confirmed=confirmed,
    )


async def helm_major(p: K8sProvider) -> int:
    res = await p.runner.run(
        ["helm", "version", "--template", "{{.Version}}"],
        cwd=p.workspace.project_dir(p.project.slug),
        timeout=60,
    )
    m = re.match(r"v(\d+)\.", res.stdout.strip()) if res.ok else None
    if not m:
        raise SDLCError("the helm CLI is not installed (https://github.com/helm/helm/releases)")
    return int(m.group(1))


def chart_values(p: K8sProvider, version: str) -> dict[str, Any]:
    from sdlc_forge.services import k8s

    registry = ((p.env.config or {}).get("values") or {}).get("REGISTRY") or "local"
    reps = int(p.cfg["replicas"])
    entry = "frontend" if "frontend" in comps(p) else "backend"
    out: dict[str, Any] = {
        "environment": p.env.name,
        "imagePullPolicy": k8s.pull_policy(p.cfg),
        "existingSecret": "app-secrets",
        "existingConfigMap": "app-config",
        "backend": {
            "image": {"repository": f"{registry}/{p.project.slug}-backend", "tag": version},
            "replicas": reps,
            "maxReplicas": max(reps, 3),
            "corsOrigins": [p.env.url.rstrip("/")] if p.env.url else [],
        },
        "ingress": {"enabled": False},
        "publicService": {
            "enabled": True,
            "port": int(p.cfg["public_port"]),
            "type": "ClusterIP" if p.cfg.get("expose") == "port-forward" else "LoadBalancer",
            "target": entry,
        },
    }
    if entry == "frontend":
        out["frontend"] = {
            "image": {"repository": f"{registry}/{p.project.slug}-frontend", "tag": version},
            "replicas": reps,
        }
    return out


async def helm_up(p: K8sProvider, version: str) -> dict[str, Any]:
    major = await helm_major(p)
    failed, docs, _ = await prepare(p, version)
    if failed:
        return failed
    base, _, _ = split(docs)
    db_only = [d for d in base if d["kind"] != "Job"]
    failed = await apply(p, db_only, "the database")
    if failed:
        return failed
    db = await p.kubectl("rollout", "status", *p._ns(), "statefulset/db", "--timeout=240s", timeout=270)
    if not db.ok:
        return {"healthy": False, "reason": "the database did not start", "output_tail": _tail(db)}
    # objects of the kubectl layout would collide with the chart's (Helm refuses to adopt them)
    await p.kubectl(
        "delete",
        "deployment,service,job",
        *p._ns(),
        "-l",
        "app.kubernetes.io/managed-by=sdlc-forge,app.kubernetes.io/component in (backend,frontend,migrate)",
        "--ignore-not-found",
        confirmed=True,
    )
    chart = p.workspace.project_path(p.project.slug, f"deploy/helm/{p.project.slug}")
    if not (chart / "Chart.yaml").is_file():
        containers.helm_generate(p.workspace, p.project, host="app.example.com")
    values_file = p.workspace.project_path(p.project.slug, f"deploy/helm/values-{p.env.name}.yaml")
    p.workspace.write_text(
        values_file,
        f"# Generated by SDLC Forge for {p.env.name} (helm upgrade --install). No secrets: the chart reads\n"
        "# the app-secrets Secret and the app-config ConfigMap applied by the k8s provider.\n"
        + yaml.safe_dump(chart_values(p, version), sort_keys=False),
    )
    rel = p.workspace.project_dir(p.project.slug)
    res = await helm(
        p,
        "upgrade",
        "--install",
        release(p),
        chart.relative_to(rel).as_posix(),
        "-f",
        values_file.relative_to(rel).as_posix(),
        "--wait",
        "--timeout",
        "5m0s",
        "--rollback-on-failure" if major >= 4 else "--atomic",
        "--description",
        f"sdlc-forge {version}",
        timeout=420,
        confirmed=True,
    )
    if not res.ok:
        return {
            "healthy": False,
            "reason": "helm upgrade failed (Helm rolled the release back)",
            "output_tail": _tail(res),
            "services": await p.status(),
        }
    return await finish(p, {"helm": {"release": release(p), "chart": f"deploy/helm/{p.project.slug}"}})


async def _revision_tag(p: K8sProvider, revision: int | None) -> str | None:
    args = ["get", "values", release(p), "-o", "json"] + (["--revision", str(revision)] if revision else [])
    res = await helm(p, *args, timeout=60)
    if not res.ok:
        return None
    tag = ((json.loads(res.stdout or "{}") or {}).get("backend") or {}).get("image", {}).get("tag")
    return str(tag) if tag else None


async def helm_revert(p: K8sProvider, version: str) -> dict[str, Any]:
    """Back to the newest revision that ran ``version`` (nothing to do when Helm already rolled back)."""
    await helm_major(p)
    if await _revision_tag(p, None) == version:
        return await finish(p, {"helm": {"release": release(p), "note": f"{version} is already deployed"}})
    hist = await helm(p, "history", release(p), "--max", "20", "-o", "json", timeout=60)
    revisions = (
        sorted((int(h["revision"]) for h in json.loads(hist.stdout or "[]")), reverse=True) if hist.ok else []
    )
    target = None
    for rev in revisions[1:]:
        if await _revision_tag(p, rev) == version:
            target = rev
            break
    if target is None:
        return await helm_up(p, version)  # no revision ran it: install that version
    res = await helm(
        p, "rollback", release(p), str(target), "--wait", "--timeout", "5m0s", timeout=420, confirmed=True
    )
    if not res.ok:
        return {"healthy": False, "reason": "helm rollback failed", "output_tail": _tail(res)}
    return await finish(p, {"helm": {"release": release(p), "rolled_back_to_revision": target}})
