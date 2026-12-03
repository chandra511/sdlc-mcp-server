"""Operations and maintenance: Prometheus + Grafana observability per compose environment, SLOs and error
budgets, incidents and blameless postmortems, scheduled backups, disaster-recovery drills, dependency updates
and the periodic maintenance report.

Operational settings live in the project at ``.sdlc/ops.json`` so they travel with the repository and the
release->maintenance gate can check them."""

from __future__ import annotations

import asyncio
import json
import math
import time
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.templates import render as render_template
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Defect, Finding, Incident, Project
from sdlc_forge.services import containers
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import get_by_key, next_key, to_dict
from sdlc_forge.services.projects import ensure_ignored
from sdlc_forge.services.testing import OPEN_DEFECT

PROMETHEUS_IMAGE = "prom/prometheus:v2.55.1"
GRAFANA_IMAGE = "grafana/grafana:11.3.1"
POSTGRES_IMAGE = "postgres:16-alpine"
SEVERITIES = ("S1", "S2", "S3", "S4")
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)  # app/core/metrics.py
DEFAULT_SLOS = [
    {"name": "availability", "kind": "availability", "objective": 99.5, "window_days": 30},
    {"name": "latency-p95", "kind": "latency", "objective": 95.0, "threshold_ms": 500, "window_days": 30},
]


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# ---- .sdlc/ops.json --------------------------------------------------------------------------------------


def _ops_path(workspace: Workspace, project: Project) -> Path:
    return workspace.project_path(project.slug, ".sdlc/ops.json")


def load(workspace: Workspace, project: Project) -> dict[str, Any]:
    path = _ops_path(workspace, project)
    if not path.is_file():
        return {"slos": [], "observability": {}, "backups": {}, "dr_drills": []}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    for k, default in (("slos", []), ("observability", {}), ("backups", {}), ("dr_drills", [])):
        data.setdefault(k, default)
    return data


def save(workspace: Workspace, project: Project, data: dict[str, Any]) -> None:
    workspace.write_text(_ops_path(workspace, project), json.dumps(data, indent=2, sort_keys=True) + "\n")


def _ports(env_name: str) -> tuple[int, int]:
    """(prometheus, grafana) host ports: staging 9091/3001, prod 9092/3002, others 9093+/3003+."""
    offset = containers.ENV_PORTS.get(env_name, 8083) - 8080
    return 9090 + offset, 3000 + offset


def _compose_env(env_name: str) -> None:
    if env_name in envs.COMPOSE_ENVS_EXCLUDED:
        raise SDLCError("observability, scheduled backups and DR drills are for compose environments")


# ---- SLOs --------------------------------------------------------------------------------------------------


def slo_define(
    workspace: Workspace,
    project: Project,
    *,
    name: str,
    kind: str,
    objective: float,
    threshold_ms: int | None,
    window_days: int,
    route: str | None,
) -> dict[str, Any]:
    if kind not in ("availability", "latency"):
        raise SDLCError("kind must be availability or latency")
    if not 50 <= objective < 100:
        raise SDLCError("objective is a percentage such as 99.5 (50 <= objective < 100)")
    if kind == "latency":
        if not threshold_ms or threshold_ms <= 0:
            raise SDLCError("a latency SLO needs threshold_ms, e.g. 300")
        if threshold_ms / 1000 not in BUCKETS:
            nearest = min(BUCKETS, key=lambda b: abs(b * 1000 - threshold_ms))
            raise SDLCError(
                f"threshold_ms must match a histogram bucket ({[int(b * 1000) for b in BUCKETS]} ms); "
                f"nearest is {int(nearest * 1000)}"
            )
    if not 1 <= window_days <= 90:
        raise SDLCError("window_days must be 1-90")
    slo = {
        "name": name.strip().lower().replace(" ", "-"),
        "kind": kind,
        "objective": objective,
        "window_days": window_days,
        **({"threshold_ms": threshold_ms} if kind == "latency" else {}),
        **({"route": route} if route else {}),
    }
    data = load(workspace, project)
    data["slos"] = [x for x in data["slos"] if x["name"] != slo["name"]] + [slo]
    save(workspace, project, data)
    return {"slo": slo, "slos": data["slos"], "note": "rerun observability_setup to refresh the alert rules"}


def slos(workspace: Workspace, project: Project) -> list[dict[str, Any]]:
    defined: list[dict[str, Any]] = load(workspace, project)["slos"]
    return defined or [dict(x) for x in DEFAULT_SLOS]


def _sel(slo: dict[str, Any], extra: str = "") -> str:
    parts = ['job="backend"']
    if slo.get("route"):
        parts.append(f'route="{slo["route"]}"')
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}"


def _slo_queries(slo: dict[str, Any], window: str) -> tuple[str, str]:
    """(good, total) PromQL for an SLO over a window."""
    if slo["kind"] == "availability":
        five_xx = 'status=~"5.."'
        total = f"sum(increase(http_requests_total{_sel(slo)}[{window}]))"
        bad = f"sum(increase(http_requests_total{_sel(slo, five_xx)}[{window}]))"
        return f"({total} - ({bad} or vector(0)))", total
    le = 'le="' + repr(float(slo["threshold_ms"]) / 1000) + '"'
    good = f"sum(increase(http_request_duration_seconds_bucket{_sel(slo, le)}[{window}]))"
    total = f"sum(increase(http_request_duration_seconds_count{_sel(slo)}[{window}]))"
    return good, total


# ---- observability stack -----------------------------------------------------------------------------------


def _alert_rules(project: Project, slo_list: list[dict[str, Any]]) -> dict[str, Any]:
    rules: list[dict[str, Any]] = [
        {
            "alert": "BackendDown",
            "expr": 'up{job="backend"} == 0',
            "for": "1m",
            "labels": {"severity": "page"},
            "annotations": {"summary": f"{project.name} backend is not answering /metrics"},
        },
        {
            "alert": "HighErrorRate",
            "expr": 'sum(rate(http_requests_total{job="backend",status=~"5.."}[5m])) '
            '/ sum(rate(http_requests_total{job="backend"}[5m])) > 0.05',
            "for": "5m",
            "labels": {"severity": "page"},
            "annotations": {"summary": "More than 5% of requests fail with 5xx"},
        },
    ]
    for slo in slo_list:
        budget = 1 - slo["objective"] / 100
        good, total = _slo_queries(slo, "1h")
        good5, total5 = _slo_queries(slo, "5m")
        # Multi-window fast burn (Google SRE workbook): 14.4x budget burn over 1h and 5m.
        rules.append(
            {
                "alert": f"SLOFastBurn_{slo['name'].replace('-', '_')}",
                "expr": f"(1 - {good} / {total}) > {14.4 * budget:.6f} and (1 - {good5} / {total5}) > "
                f"{14.4 * budget:.6f}",
                "for": "2m",
                "labels": {"severity": "page", "slo": slo["name"]},
                "annotations": {
                    "summary": f"SLO {slo['name']} ({slo['objective']}%) is burning its error budget 14x "
                    "too fast"
                },
            }
        )
    return {"groups": [{"name": f"{project.slug}-rules", "rules": rules}]}


def _panel(pid: int, title: str, exprs: list[tuple[str, str]], unit: str, x: int, y: int) -> dict[str, Any]:
    return {
        "id": pid,
        "type": "timeseries",
        "title": title,
        "datasource": {"type": "prometheus", "uid": "prometheus"},
        "gridPos": {"h": 8, "w": 12, "x": x, "y": y},
        "fieldConfig": {"defaults": {"unit": unit}, "overrides": []},
        "targets": [
            {"refId": chr(65 + i), "expr": e, "legendFormat": legend} for i, (e, legend) in enumerate(exprs)
        ],
    }


def _dashboard(project: Project) -> dict[str, Any]:
    j = '{job="backend"}'
    return {
        "uid": f"{project.slug}-red"[:40],
        "title": f"{project.name} - service RED",
        "tags": ["sdlc-forge", project.slug],
        "timezone": "browser",
        "schemaVersion": 39,
        "refresh": "30s",
        "time": {"from": "now-1h", "to": "now"},
        "panels": [
            _panel(
                1,
                "Requests per second by route",
                [(f"sum by (route) (rate(http_requests_total{j}[1m]))", "{{route}}")],
                "reqps",
                0,
                0,
            ),
            _panel(
                2,
                "Error ratio (5xx, 4xx)",
                [
                    (
                        'sum(rate(http_requests_total{job="backend",status=~"5.."}[1m])) / '
                        f"sum(rate(http_requests_total{j}[1m]))",
                        "5xx",
                    ),
                    (
                        'sum(rate(http_requests_total{job="backend",status=~"4.."}[1m])) / '
                        f"sum(rate(http_requests_total{j}[1m]))",
                        "4xx",
                    ),
                ],
                "percentunit",
                12,
                0,
            ),
            _panel(
                3,
                "Latency p50 / p95 / p99",
                [
                    (
                        f"histogram_quantile({q}, sum by (le) (rate(http_request_duration_seconds_bucket{j}[5m])))",
                        f"p{int(q * 100)}",
                    )
                    for q in (0.5, 0.95, 0.99)
                ],
                "s",
                0,
                8,
            ),
            _panel(
                4,
                "In-flight requests and availability",
                [(f"sum(http_requests_in_progress{j})", "in flight"), (f"up{j}", "up")],
                "short",
                12,
                8,
            ),
        ],
    }


def observability_setup(
    s: Session, vault: Vault, workspace: Workspace, project: Project, env_name: str
) -> dict[str, Any]:
    _compose_env(env_name)
    envs.get_env(s, project, env_name)
    root = workspace.project_dir(project.slug)
    if not (root / "backend" / "app" / "core" / "metrics.py").is_file():
        raise SDLCError("the backend has no /metrics endpoint yet; rerun backend_generate first")
    slo_list = slos(workspace, project)
    obs = root / "deploy" / "observability"
    prom = {
        "global": {"scrape_interval": "15s", "evaluation_interval": "15s"},
        "rule_files": ["/etc/prometheus/alerts.yml"],
        "scrape_configs": [
            {
                "job_name": "backend",
                "metrics_path": "/metrics",
                "static_configs": [{"targets": ["backend:8000"]}],
            },
            {"job_name": "prometheus", "static_configs": [{"targets": ["localhost:9090"]}]},
        ],
    }
    header = "# Generated by SDLC Forge (observability_setup). Regenerated on each run.\n"
    files = {
        obs / "prometheus" / "prometheus.yml": header + yaml.safe_dump(prom, sort_keys=False),
        obs / "prometheus" / "alerts.yml": header
        + yaml.safe_dump(_alert_rules(project, slo_list), sort_keys=False, width=1000),
        obs / "grafana" / "provisioning" / "datasources" / "prometheus.yml": header
        + yaml.safe_dump(
            {
                "apiVersion": 1,
                "datasources": [
                    {
                        "name": "Prometheus",
                        "uid": "prometheus",
                        "type": "prometheus",
                        "access": "proxy",
                        "url": "http://prometheus:9090",
                        "isDefault": True,
                        "editable": False,
                    }
                ],
            },
            sort_keys=False,
        ),
        obs / "grafana" / "provisioning" / "dashboards" / "sdlc-forge.yml": header
        + yaml.safe_dump(
            {
                "apiVersion": 1,
                "providers": [
                    {
                        "name": "sdlc-forge",
                        "type": "file",
                        "disableDeletion": True,
                        "allowUiUpdates": False,
                        "options": {"path": "/var/lib/grafana/dashboards"},
                    }
                ],
            },
            sort_keys=False,
        ),
        obs / "grafana" / "dashboards" / "service-red.json": json.dumps(_dashboard(project), indent=2) + "\n",
    }
    hardening = {"security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"]}
    compose_doc = {
        "services": {
            "prometheus": {
                "image": PROMETHEUS_IMAGE,
                "command": [
                    "--config.file=/etc/prometheus/prometheus.yml",
                    "--storage.tsdb.path=/prometheus",
                    "--storage.tsdb.retention.time=15d",
                    "--web.enable-lifecycle",
                ],
                "volumes": ["./observability/prometheus:/etc/prometheus:ro", "prometheus-data:/prometheus"],
                "ports": ["127.0.0.1:${PROMETHEUS_PORT:-9090}:9090"],
                "networks": ["app"],
                "restart": "unless-stopped",
                **hardening,
            },
            "grafana": {
                "image": GRAFANA_IMAGE,
                "environment": {
                    "GF_SECURITY_ADMIN_USER": "admin",
                    "GF_SECURITY_ADMIN_PASSWORD": "${GRAFANA_ADMIN_PASSWORD:?run observability_setup}",
                    "GF_AUTH_ANONYMOUS_ENABLED": "true",
                    "GF_AUTH_ANONYMOUS_ORG_ROLE": "Viewer",
                    "GF_USERS_ALLOW_SIGN_UP": "false",
                    "GF_ANALYTICS_REPORTING_ENABLED": "false",
                    "GF_ANALYTICS_CHECK_FOR_UPDATES": "false",
                    "GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH": "/var/lib/grafana/dashboards/service-red.json",
                },
                "volumes": [
                    "./observability/grafana/provisioning:/etc/grafana/provisioning:ro",
                    "./observability/grafana/dashboards:/var/lib/grafana/dashboards:ro",
                    "grafana-data:/var/lib/grafana",
                ],
                "ports": ["127.0.0.1:${GRAFANA_PORT:-3000}:3000"],
                "depends_on": ["prometheus"],
                "networks": ["app"],
                "restart": "unless-stopped",
                **hardening,
            },
        },
        "volumes": {"prometheus-data": {}, "grafana-data": {}},
        # join the application's network so Prometheus can scrape backend:8000 directly
        "networks": {"app": {"external": True, "name": "${APP_NETWORK:?render the environment first}"}},
    }
    files[root / "deploy" / "compose.observability.yaml"] = header + yaml.safe_dump(
        compose_doc, sort_keys=False
    )
    written = []
    for path, text in files.items():
        workspace.write_text(path, text)
        written.append(workspace.relative(path))
    created_secret = False
    env = envs.get_env(s, project, env_name)
    if not any(x.name == "GRAFANA_ADMIN_PASSWORD" for x in envs._secrets(s, env)):
        envs.secret_put(
            s, vault, project, env_name, "GRAFANA_ADMIN_PASSWORD", vault.generate(32), "generated"
        )
        created_secret = True
    prom_port, graf_port = _ports(env_name)
    for key, value in (("PROMETHEUS_PORT", prom_port), ("GRAFANA_PORT", graf_port)):
        if str((env.config or {}).get("values", {}).get(key) or "") != str(value):
            envs.config_set(s, project, env_name, key, str(value))
    data = load(workspace, project)
    data["observability"][env_name] = {
        "prometheus_url": f"http://127.0.0.1:{prom_port}",
        "grafana_url": f"http://127.0.0.1:{graf_port}",
        "configured_at": _now(),
        "slos": [x["name"] for x in slo_list],
    }
    save(workspace, project, data)
    return {
        "env": env_name,
        "files": written,
        "slos": slo_list,
        "grafana_admin_password": "generated and stored as secret GRAFANA_ADMIN_PASSWORD"
        if created_secret
        else "existing secret GRAFANA_ADMIN_PASSWORD",
        **data["observability"][env_name],
        "next": "observability_up starts Prometheus and Grafana (anonymous users can view dashboards)",
    }


def _obs_args(workspace: Workspace, project: Project, env_name: str, kind: str) -> list[str]:
    root = workspace.project_dir(project.slug)
    file = root / "deploy" / f"compose.{kind}.yaml"
    if not file.is_file():
        raise SDLCError(
            f"deploy/compose.{kind}.yaml is missing; run "
            f"{'observability_setup' if kind == 'observability' else 'backup_schedule'} first"
        )
    return [
        "docker",
        "compose",
        "-p",
        f"{project.slug}-{env_name}-{kind}",
        "-f",
        str(file),
        "--env-file",
        str(envs.env_file(workspace, project, env_name)),
    ]


async def stack(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    kind: str,
    action: str,
) -> dict[str, Any]:
    """Start (up) or stop (down) the observability or backup sidecar stack of an environment."""
    _compose_env(env_name)
    envs.render(s, vault, workspace, project, env_name)
    args = _obs_args(workspace, project, env_name, kind)
    extra = ["up", "-d", "--remove-orphans"] if action == "up" else ["down", "--remove-orphans"]
    res = await runner.run([*args, *extra], cwd=workspace.project_dir(project.slug), timeout=600)
    out: dict[str, Any] = {
        "ok": res.ok,
        "env": env_name,
        "stack": kind,
        "action": action,
        "output_tail": (res.stdout + res.stderr).strip().splitlines()[-12:],
    }
    if not res.ok and "network" in (res.stderr or "") and "not found" in (res.stderr or ""):
        out["hint"] = (
            f"start the application first (env_up or deploy to {env_name}); this stack joins its network"
        )
    if res.ok and kind == "observability" and action == "up":
        info = load(workspace, project)["observability"].get(env_name, {})
        out.update(info)
        out["ready"] = await _wait_http(info.get("prometheus_url", "") + "/-/ready", 60)
    return out


async def _wait_http(url: str, timeout: float) -> bool:
    from sdlc_forge.services import testing as tst

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if tst._get(url, timeout=3)[0] == 200:
                return True
        except OSError:
            pass
        await asyncio.sleep(2)
    return False


# ---- Prometheus queries ----------------------------------------------------------------------------------


def _prom_url(workspace: Workspace, project: Project, env_name: str) -> str:
    info = load(workspace, project)["observability"].get(env_name)
    if not info:
        raise SDLCError(f"no observability for {env_name}; run observability_setup and observability_up")
    return str(info["prometheus_url"])


def _query(base: str, promql: str) -> list[dict[str, Any]]:
    from sdlc_forge.services import testing as tst

    url = f"{base}/api/v1/query?{urllib.parse.urlencode({'query': promql})}"
    try:
        status, _, body = tst._get(url, timeout=10)
    except OSError as exc:
        raise SDLCError(f"Prometheus is not reachable at {base} ({exc}); run observability_up") from exc
    doc = json.loads(body or b"{}")
    if status != 200 or doc.get("status") != "success":
        raise SDLCError(f"Prometheus query failed ({status}): {doc.get('error', body[:200])}")
    result: list[dict[str, Any]] = doc["data"]["result"]
    return result


def _scalar(base: str, promql: str) -> float | None:
    rows = _query(base, promql)
    if not rows:
        return None
    v = float(rows[0]["value"][1])
    return None if math.isnan(v) or math.isinf(v) else v


def metrics_snapshot(
    workspace: Workspace, project: Project, env_name: str, window: str = "5m"
) -> dict[str, Any]:
    if not window[:-1].isdigit() or window[-1] not in "smhd":
        raise SDLCError("window looks like 5m, 1h or 1d")
    base = _prom_url(workspace, project, env_name)
    j = '{job="backend"}'
    per_route = _query(base, f"sum by (route) (rate(http_requests_total{j}[{window}]))")
    errors = _query(
        base, f'sum by (route) (rate(http_requests_total{{job="backend",status=~"5.."}}[{window}]))'
    )
    p95_route = _query(
        base,
        f"histogram_quantile(0.95, sum by (le, route) (rate(http_request_duration_seconds_bucket{j}[{window}])))",
    )
    err_map = {r["metric"].get("route"): float(r["value"][1]) for r in errors}
    p95_map = {r["metric"].get("route"): float(r["value"][1]) for r in p95_route}
    routes = []
    for r in sorted((r for r in per_route if float(r["value"][1]) > 0), key=lambda r: -float(r["value"][1])):
        route = r["metric"].get("route")
        rps = float(r["value"][1])
        p95 = p95_map.get(route)
        routes.append(
            {
                "route": route,
                "rps": round(rps, 4),
                "error_ratio": round(err_map.get(route, 0.0) / rps, 4) if rps else 0.0,
                "p95_ms": None if p95 is None or math.isnan(p95) else round(p95 * 1000, 1),
            }
        )
    total = _scalar(base, f"sum(rate(http_requests_total{j}[{window}]))")
    bad = _scalar(base, f'sum(rate(http_requests_total{{job="backend",status=~"5.."}}[{window}]))') or 0.0
    p95 = _scalar(
        base,
        f"histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{j}[{window}])))",
    )
    up = _scalar(base, f"up{j}")
    from sdlc_forge.services import testing as tst

    _, _, body = tst._get(f"{base}/api/v1/alerts", timeout=10)
    alerts = [
        {"alert": a["labels"].get("alertname"), "state": a.get("state"), "since": a.get("activeAt")}
        for a in json.loads(body or b"{}").get("data", {}).get("alerts", [])
    ]
    return {
        "env": env_name,
        "window": window,
        "backend_up": up == 1.0,
        "rps": round(total or 0.0, 4),
        "error_ratio": round(bad / total, 4) if total else 0.0,
        "p95_ms": round(p95 * 1000, 1) if p95 is not None else None,
        "routes": routes[:25],
        "alerts": alerts,
    }


def slo_report(
    workspace: Workspace, project: Project, env_name: str, window: str | None = None
) -> dict[str, Any]:
    base = _prom_url(workspace, project, env_name)
    out = []
    for slo in slos(workspace, project):
        w = window or f"{slo['window_days']}d"
        good_q, total_q = _slo_queries(slo, w)
        total = _scalar(base, total_q)
        good = _scalar(base, good_q)
        target = slo["objective"] / 100
        row: dict[str, Any] = {
            "slo": slo["name"],
            "kind": slo["kind"],
            "objective": slo["objective"],
            "window": w,
        }
        if slo["kind"] == "latency":
            row["threshold_ms"] = slo["threshold_ms"]
        if not total or good is None:
            out.append({**row, "status": "no_data", "requests": 0})
            continue
        actual = max(0.0, min(1.0, good / total))
        allowed_bad = (1 - target) * total
        consumed = (total - good) / allowed_bad if allowed_bad else 0.0
        out.append(
            {
                **row,
                "requests": round(total),
                "actual": round(actual * 100, 3),
                "met": actual >= target,
                "error_budget_remaining_pct": round(min(1.0, max(0.0, 1 - consumed)) * 100, 1),
                "status": "met" if actual >= target else "breached",
            }
        )
    return {"env": env_name, "slos": out, "all_met": all(x["status"] in ("met", "no_data") for x in out)}


# ---- incidents ---------------------------------------------------------------------------------------------


def incident_dict(i: Incident) -> dict[str, Any]:
    d = to_dict(i)
    if i.resolved_at:
        opened = i.created_at if i.created_at.tzinfo else i.created_at.replace(tzinfo=UTC)
        resolved = i.resolved_at if i.resolved_at.tzinfo else i.resolved_at.replace(tzinfo=UTC)
        d["minutes_to_resolve"] = round((resolved - opened).total_seconds() / 60, 1)
    return d


def incident_open(
    s: Session,
    project: Project,
    *,
    title: str,
    severity: str,
    impact: str,
    environment: str | None,
    commander: str | None,
) -> dict[str, Any]:
    if severity not in SEVERITIES:
        raise SDLCError("severity is S1 (outage) .. S4 (minor)")
    inc = Incident(
        project_id=project.id,
        key=next_key(s, project, "INC"),
        title=title.strip(),
        severity=severity,
        status="open",
        environment=environment,
        commander=commander,
        impact=impact.strip(),
        timeline=[{"at": _now(), "event": "opened", "note": impact.strip()}],
        actions=[],
    )
    s.add(inc)
    s.flush()
    return {
        **incident_dict(inc),
        "next": "record what you learn and do with incident_update; S1/S2 deserve a status update to the "
        "client and a postmortem after incident_resolve",
    }


def incident_update(
    s: Session, project: Project, key: str, note: str, status: str | None, severity: str | None
) -> dict[str, Any]:
    inc = get_by_key(s, Incident, project, key)
    if inc.status == "resolved":
        raise SDLCError(f"{inc.key} is resolved")
    event = "note"
    if status:
        if status not in ("open", "mitigated"):
            raise SDLCError("status is open or mitigated here; use incident_resolve to close")
        if status != inc.status:
            event, inc.status = status, status
    if severity and severity != inc.severity:
        if severity not in SEVERITIES:
            raise SDLCError("severity is S1..S4")
        note = f"{note} (severity {inc.severity} -> {severity})"
        inc.severity = severity
    inc.timeline = [*inc.timeline, {"at": _now(), "event": event, "note": note.strip()}]
    return incident_dict(inc)


def incident_resolve(
    s: Session, project: Project, key: str, root_cause: str, resolution: str, actions: list[str]
) -> dict[str, Any]:
    inc = get_by_key(s, Incident, project, key)
    if len(root_cause.strip()) < 10:
        raise SDLCError("describe the root cause (at least a sentence)")
    inc.status = "resolved"
    inc.root_cause = root_cause.strip()
    inc.resolved_at = datetime.now(UTC)
    inc.actions = [*inc.actions, *({"action": a.strip(), "done": False} for a in actions if a.strip())]
    inc.timeline = [*inc.timeline, {"at": _now(), "event": "resolved", "note": resolution.strip()}]
    s.flush()
    return {**incident_dict(inc), "next": "postmortem_generate writes the blameless postmortem"}


def incident_list(s: Session, project: Project, status: str | None) -> list[dict[str, Any]]:
    stmt = select(Incident).where(Incident.project_id == project.id)
    if status:
        stmt = stmt.where(Incident.status == status)
    return [incident_dict(i) for i in s.scalars(stmt.order_by(Incident.created_at.desc()))]


def postmortem(s: Session, workspace: Workspace, project: Project, key: str) -> dict[str, Any]:
    inc = get_by_key(s, Incident, project, key)
    if inc.status != "resolved":
        raise SDLCError(f"{inc.key} is not resolved yet (incident_resolve)")
    text = render_template("docs/postmortem.md.j2", project=project, incident=incident_dict(inc))
    path = workspace.project_path(project.slug, f"docs/postmortems/{inc.key}.md")
    workspace.write_text(path, text)
    inc.postmortem_path = workspace.relative(path)
    return {"incident": inc.key, "file": inc.postmortem_path, "actions": inc.actions}


# ---- scheduled backups and DR drills ---------------------------------------------------------------------


def backup_schedule(
    s: Session, workspace: Workspace, project: Project, env_name: str, interval_hours: int, keep_days: int
) -> dict[str, Any]:
    _compose_env(env_name)
    envs.get_env(s, project, env_name)
    if not 1 <= interval_hours <= 168 or not 1 <= keep_days <= 365:
        raise SDLCError("interval_hours is 1-168 and keep_days 1-365")
    script = (
        "set -eu; mkdir -p /backups; "
        "while true; do "
        "f=/backups/$${ENVIRONMENT}-$$(date -u +%Y%m%d-%H%M%S).dump; "
        'if pg_dump -h db -U "$${POSTGRES_USER}" -d "$${POSTGRES_DB}" -Fc -f "$$f.part"; '
        'then mv "$$f.part" "$$f"; echo "backup ok $$f"; else rm -f "$$f.part"; echo \'backup FAILED\'; fi; '
        'find /backups -maxdepth 1 -name "$${ENVIRONMENT}-*.dump" -mtime +$${KEEP_DAYS} -delete; '
        "sleep $${INTERVAL_SECONDS}; done"
    )
    doc = {
        "services": {
            "backup": {
                "image": POSTGRES_IMAGE,
                "entrypoint": ["sh", "-c", script],
                "environment": {
                    "ENVIRONMENT": "${ENVIRONMENT:?}",
                    "POSTGRES_USER": "${POSTGRES_USER:?}",
                    "POSTGRES_DB": "${POSTGRES_DB:?}",
                    "PGPASSWORD": "${POSTGRES_PASSWORD:?}",
                    "INTERVAL_SECONDS": str(interval_hours * 3600),
                    "KEEP_DAYS": str(keep_days),
                },
                "volumes": ["../.sdlc/backups:/backups"],
                "networks": ["app"],
                "restart": "unless-stopped",
                "security_opt": ["no-new-privileges:true"],
            }
        },
        "networks": {"app": {"external": True, "name": "${APP_NETWORK:?render the environment first}"}},
    }
    ensure_ignored(workspace.project_dir(project.slug))
    path = workspace.project_path(project.slug, "deploy/compose.backup.yaml")
    workspace.write_text(
        path,
        "# Generated by SDLC Forge (backup_schedule): periodic pg_dump of the environment database.\n"
        + yaml.safe_dump(doc, sort_keys=False, width=1000),
    )
    data = load(workspace, project)
    data["backups"][env_name] = {
        "interval_hours": interval_hours,
        "keep_days": keep_days,
        "configured_at": _now(),
    }
    save(workspace, project, data)
    return {
        "env": env_name,
        "file": workspace.relative(path),
        **data["backups"][env_name],
        "rpo_hours": interval_hours,
        "next": "backup_up starts the backup sidecar next to the running environment; dr_drill proves a "
        "backup restores",
    }


def _backups(workspace: Workspace, project: Project, env_name: str) -> list[Path]:
    folder = workspace.project_path(project.slug, ".sdlc/backups")
    if not folder.is_dir():
        return []
    return sorted(folder.glob(f"{env_name}-*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)


_COUNT_SQL = (
    "select table_name || '=' || (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', "
    "table_schema, table_name), false, true, '')))[1]::text from information_schema.tables "
    "where table_schema = 'public' and table_type = 'BASE TABLE' order by table_name"
)


def _parse_counts(text: str) -> dict[str, int]:
    out = {}
    for line in text.splitlines():
        name, _, n = line.strip().partition("=")
        if name and n.isdigit():
            out[name] = int(n)
    return out


async def dr_drill(
    s: Session, workspace: Workspace, runner: Runner, project: Project, env_name: str, backup: str | None
) -> dict[str, Any]:
    """Restore a backup into a throw-away PostgreSQL container and verify it: measures the restore time (RTO)
    and the backup age (RPO), and compares table row counts with the live database when it is running."""
    _compose_env(env_name)
    candidates = _backups(workspace, project, env_name)
    if backup:
        candidates = [p for p in candidates if p.name == backup.rsplit("/", 1)[-1]]
    if not candidates:
        raise SDLCError(f"no {env_name} backup to drill with; run db_backup_env (or backup_schedule) first")
    src = candidates[0]
    root = workspace.project_dir(project.slug)
    user = containers.db_name(project)
    name = f"{project.slug}-dr-{time.strftime('%Y%m%d%H%M%S')}"
    steps: list[dict[str, Any]] = []
    started = time.monotonic()
    result: dict[str, Any] = {"env": env_name, "backup": workspace.relative(src)}
    age_h = (time.time() - src.stat().st_mtime) / 3600

    async def docker(*args: str, timeout: float = 300) -> Any:
        return await runner.run(["docker", *args], cwd=root, timeout=timeout)

    try:
        res = await docker(
            "run",
            "-d",
            "--name",
            name,
            "--label",
            "sdlc-forge.dr-drill=1",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            f"POSTGRES_USER={user}",
            "-e",
            f"POSTGRES_DB={user}",
            "--tmpfs",
            "/var/lib/postgresql/data",
            POSTGRES_IMAGE,
        )
        steps.append({"step": "start scratch database", "ok": res.ok})
        if not res.ok:
            raise SDLCError(f"docker run failed: {(res.stderr or res.stdout).strip()[-300:]}")
        ready = False
        for _ in range(60):  # TCP only listens after initdb finished, unlike the unix socket
            if (await docker("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", user, timeout=20)).ok:
                ready = True
                break
            await asyncio.sleep(1)
        steps.append({"step": "database ready", "ok": ready})
        if not ready:
            raise SDLCError("the scratch database did not become ready")
        restore_start = time.monotonic()
        cp = await docker("cp", str(src), f"{name}:/tmp/drill.dump")
        res = await docker(
            "exec",
            name,
            "pg_restore",
            "-U",
            user,
            "-d",
            user,
            "--no-owner",
            "--exit-on-error",
            "/tmp/drill.dump",  # noqa: S108 - path inside the scratch container
            timeout=1800,
        )
        restore_s = time.monotonic() - restore_start
        steps.append(
            {
                "step": "pg_restore",
                "ok": cp.ok and res.ok,
                "seconds": round(restore_s, 1),
                **({} if res.ok else {"error": res.stderr.strip()[-300:]}),
            }
        )
        ver = await docker(
            "exec", name, "psql", "-U", user, "-d", user, "-tAc", "select version_num from alembic_version"
        )
        counts = await docker("exec", name, "psql", "-U", user, "-d", user, "-tAc", _COUNT_SQL)
        restored = _parse_counts(counts.stdout)
        result.update(
            alembic_version=ver.stdout.strip() or None,
            tables=restored,
        )
        steps.append({"step": "verify schema and data", "ok": bool(restored) and bool(ver.stdout.strip())})
        try:  # the live database is optional: the environment may not exist or be running here
            live = await envs.compose(
                runner,
                workspace,
                project,
                env_name,
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                user,
                "-d",
                user,
                "-tAc",
                _COUNT_SQL,
                timeout=60,
            )
            if live.ok:
                live_counts = _parse_counts(live.stdout)
                result["differences_from_live"] = {
                    t: {"backup": restored.get(t), "live": live_counts.get(t)}
                    for t in sorted(set(restored) | set(live_counts))
                    if restored.get(t) != live_counts.get(t)
                }
                result["live_compared"] = True
            else:
                result["live_compared"] = False
        except SDLCError:
            result["live_compared"] = False
    except SDLCError as exc:
        result["error"] = str(exc)
    finally:
        await docker("rm", "-f", "-v", name, timeout=120)
    ok = all(x["ok"] for x in steps) and len(steps) >= 4 and "error" not in result
    result.update(
        ok=ok,
        steps=steps,
        rto_seconds=round(time.monotonic() - started, 1),
        rpo_hours=round(age_h, 2),
        at=_now(),
    )
    data = load(workspace, project)
    record = {
        k: result.get(k) for k in ("at", "env", "backup", "ok", "rto_seconds", "rpo_hours", "alembic_version")
    }
    record["tables"] = len(result.get("tables") or {})
    data["dr_drills"] = [*data["dr_drills"], record][-20:]
    save(workspace, project, data)
    return result


# ---- dependencies and the maintenance report -------------------------------------------------------------


def _semver_kind(old: str, new: str) -> str:
    a, b = old.split("."), new.split(".")
    if a[:1] != b[:1]:
        return "major"
    if a[:2] != b[:2]:
        return "minor"
    return "patch"


async def dependency_updates(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    out: dict[str, Any] = {}
    venv_py = Runner.venv_python(root / "backend" / ".venv")
    if venv_py.is_file():
        res = await runner.run(
            [
                str(venv_py),
                "-m",
                "pip",
                "list",
                "--outdated",
                "--format",
                "json",
                "--disable-pip-version-check",
            ],
            cwd=root / "backend",
            timeout=300,
        )
        try:
            rows = json.loads(res.stdout or "[]")
            out["backend"] = [
                {
                    "package": r["name"],
                    "current": r["version"],
                    "latest": r["latest_version"],
                    "kind": _semver_kind(r["version"], r["latest_version"]),
                }
                for r in rows
                if r["name"].lower() not in ("pip", "setuptools", "wheel")
            ]
        except (json.JSONDecodeError, KeyError):
            out["backend_error"] = (res.stderr or res.stdout).strip()[-300:]
    if (root / "frontend" / "package.json").is_file():
        res = await runner.run(["npm", "outdated", "--json"], cwd=root / "frontend", timeout=300)
        try:  # npm exits 1 when something is outdated
            doc = json.loads(res.stdout or "{}")
            out["frontend"] = [
                {
                    "package": name,
                    "current": v.get("current"),
                    "wanted": v.get("wanted"),
                    "latest": v.get("latest"),
                    "kind": _semver_kind(v.get("current") or "0", v.get("latest") or "0"),
                }
                for name, v in sorted(doc.items())
            ]
        except json.JSONDecodeError:
            out["frontend_error"] = (res.stderr or res.stdout).strip()[-300:]
    counts: dict[str, int] = {"major": 0, "minor": 0, "patch": 0}
    for side in ("backend", "frontend"):
        for row in out.get(side, []):
            counts[row["kind"]] += 1
    out["summary"] = counts
    out["advice"] = (
        "apply patch and minor updates (backend_add_dependency / frontend deps), run the tests and scans, and "
        "plan major upgrades as stories"
    )
    return out


async def maintenance_report(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, include_dependencies: bool
) -> dict[str, Any]:
    data = load(workspace, project)
    incidents = incident_list(s, project, None)
    defects = [
        to_dict(d)
        for d in s.scalars(
            select(Defect).where(Defect.project_id == project.id, Defect.status.in_(OPEN_DEFECT))
        )
    ]
    findings = [
        to_dict(f)
        for f in s.scalars(select(Finding).where(Finding.project_id == project.id, Finding.status == "open"))
    ]
    slo_rows: dict[str, Any] = {}
    for env_name in data["observability"]:
        try:
            slo_rows[env_name] = slo_report(workspace, project, env_name)
        except SDLCError as exc:
            slo_rows[env_name] = {"error": str(exc)}
    deps = await dependency_updates(workspace, runner, project) if include_dependencies else None
    backups = {
        env: [{"file": p.name, "bytes": p.stat().st_size} for p in _backups(workspace, project, env)[:5]]
        for env in {*data["backups"], *data["observability"]}
    }
    ctx = {
        "project": project,
        "date": datetime.now(UTC).date().isoformat(),
        "incidents": incidents,
        "defects": defects,
        "findings": findings,
        "slo": slo_rows,
        "deps": deps,
        "ops": data,
        "backups": backups,
    }
    path = workspace.project_path(project.slug, f"docs/maintenance/report-{ctx['date']}.md")
    workspace.write_text(path, render_template("docs/maintenance_report.md.j2", **ctx))
    return {
        "file": workspace.relative(path),
        "open_incidents": sum(1 for i in incidents if i["status"] != "resolved"),
        "open_defects": len(defects),
        "open_findings": len(findings),
        "slo": {k: v.get("all_met", v.get("error")) for k, v in slo_rows.items()},
        "dependency_updates": deps["summary"] if deps else None,
        "last_dr_drill": data["dr_drills"][-1] if data["dr_drills"] else None,
    }
