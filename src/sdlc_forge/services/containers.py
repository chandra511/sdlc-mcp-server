"""Containers: Dockerfile checks, Docker Compose environments, a Helm chart, image builds and pushes."""

from __future__ import annotations

import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Build, Project
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import packs
from sdlc_forge.services.common import to_dict

COMPONENTS = ("backend", "frontend")
ENV_PORTS = {"dev": 8080, "staging": 8081, "prod": 8082}  # local compose environments
_IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:-]{0,200}$")
_REGISTRY_RE = re.compile(r"^[a-z0-9.-]+(:\d+)?(/[a-z0-9._-]+)*$")


def surfaces(project: Project) -> list[str]:
    stack = project.stack or {}
    return [c for c in COMPONENTS if (stack.get(c) or {}).get("scaffolded")]


def require(project: Project) -> list[str]:
    found = surfaces(project)
    if "backend" not in found:
        raise SDLCError("scaffold the backend first (backend_scaffold)")
    return found


def db_name(project: Project) -> str:
    return re.sub(r"\W", "_", project.slug)


# ---- Dockerfile checks --------------------------------------------------------------------------


def lint_dockerfile(text: str, path: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    lines = text.splitlines()
    stages: list[dict[str, Any]] = []
    for i, raw in enumerate(lines, 1):
        line = raw.strip()
        upper = line.upper()
        if upper.startswith("FROM "):
            image = line.split()[1]
            stages.append({"image": image, "line": i, "user": None, "healthcheck": False})
            if (
                image.lower() != "scratch"
                and ("@" not in image)
                and (":" not in image or image.endswith(":latest"))
            ):
                items.append(
                    {
                        "rule": "docker:unpinned-base",
                        "severity": "medium",
                        "file": path,
                        "line": i,
                        "title": f"Base image {image} is not pinned to a version tag",
                    }
                )
        elif upper.startswith("USER ") and stages:
            stages[-1]["user"] = line.split()[1]
        elif upper.startswith("HEALTHCHECK") and stages:
            stages[-1]["healthcheck"] = True
        elif upper.startswith("ADD ") and re.search(r"https?://", line):
            items.append(
                {
                    "rule": "docker:add-url",
                    "severity": "medium",
                    "file": path,
                    "line": i,
                    "title": "ADD downloads a URL without verification; use RUN curl + checksum",
                }
            )
        elif re.match(r"^(ENV|ARG)\s+\S*(SECRET|PASSWORD|TOKEN|PRIVATE_KEY|API_KEY)\S*", upper):
            items.append(
                {
                    "rule": "docker:secret-in-image",
                    "severity": "high",
                    "file": path,
                    "line": i,
                    "title": "Secret-looking variable baked into the image; pass it at runtime instead",
                }
            )
        elif "APT-GET INSTALL" in upper and "--NO-INSTALL-RECOMMENDS" not in upper:
            items.append(
                {
                    "rule": "docker:apt-recommends",
                    "severity": "low",
                    "file": path,
                    "line": i,
                    "title": "apt-get install without --no-install-recommends makes the image bigger",
                }
            )
        elif re.search(r"curl[^|]*\|\s*(ba)?sh", line):
            items.append(
                {
                    "rule": "docker:curl-pipe-sh",
                    "severity": "high",
                    "file": path,
                    "line": i,
                    "title": "Piping a download into a shell runs unverified code",
                }
            )
    if not stages:
        return [{"rule": "docker:no-from", "severity": "high", "file": path, "title": "No FROM instruction"}]
    final = stages[-1]
    unprivileged = "unprivileged" in final["image"] or (
        "distroless" in final["image"] and "nonroot" in final["image"]
    )
    if final["user"] in (None, "root", "0") and not unprivileged:
        items.append(
            {
                "rule": "docker:runs-as-root",
                "severity": "high",
                "file": path,
                "line": final["line"],
                "title": "The final stage runs as root; add a non-root USER",
            }
        )
    if not final["healthcheck"]:
        items.append(
            {
                "rule": "docker:no-healthcheck",
                "severity": "low",
                "file": path,
                "line": final["line"],
                "title": "No HEALTHCHECK in the final stage",
            }
        )
    return items


def dockerfile_check(s: Session, workspace: Workspace, project: Project) -> dict[str, Any]:
    found = require(project)
    out: dict[str, Any] = {}
    all_items = []
    for comp in found:
        path = workspace.project_path(project.slug, f"{comp}/Dockerfile")
        if not path.is_file():
            out[comp] = {"ok": False, "error": f"{comp}/Dockerfile is missing"}
            continue
        items = lint_dockerfile(path.read_text(encoding="utf-8"), f"{comp}/Dockerfile")
        ignore = workspace.project_path(project.slug, f"{comp}/.dockerignore")
        if not ignore.is_file():
            items.append(
                {
                    "rule": "docker:no-dockerignore",
                    "severity": "medium",
                    "file": f"{comp}/.dockerignore",
                    "title": "No .dockerignore: local env files and dependencies may end up in the image",
                }
            )
        elif ".env" not in ignore.read_text(encoding="utf-8"):
            items.append(
                {
                    "rule": "docker:env-not-ignored",
                    "severity": "high",
                    "file": f"{comp}/.dockerignore",
                    "title": ".dockerignore does not exclude .env files",
                }
            )
        all_items += items
        out[comp] = {"ok": not [i for i in items if i["severity"] == "high"], "issues": items}
    rec = fnd.record_scan(
        s,
        project,
        category="dockerfile",
        tool="sdlc-forge-dockerfile",
        target="repo",
        ok=all(v.get("ok") for v in out.values()),
        summary={"issues": len(all_items)},
        findings=all_items,
    )
    return {**out, "scan_id": rec["scan_id"]}


# ---- Docker Compose -------------------------------------------------------------------------------


def _compose_base(project: Project, found: list[str]) -> dict[str, Any]:
    slug = project.slug
    hardening = {"security_opt": ["no-new-privileges:true"], "cap_drop": ["ALL"], "read_only": True}
    services: dict[str, Any] = {
        "db": {
            "image": "postgres:16-alpine",
            "environment": {
                "POSTGRES_USER": "${POSTGRES_USER:?set POSTGRES_USER}",
                "POSTGRES_PASSWORD": "${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD}",
                "POSTGRES_DB": "${POSTGRES_DB:?set POSTGRES_DB}",
            },
            "volumes": ["db-data:/var/lib/postgresql/data"],
            "healthcheck": {
                "test": ["CMD-SHELL", "pg_isready -U $${POSTGRES_USER} -d $${POSTGRES_DB}"],
                "interval": "5s",
                "timeout": "3s",
                "retries": 20,
            },
            "restart": "unless-stopped",
            "networks": ["internal"],
        },
    }
    backend_env = {
        "ENVIRONMENT": "${ENVIRONMENT:?set ENVIRONMENT}",
        "DATABASE_URL": "postgresql+psycopg://${POSTGRES_USER}:${POSTGRES_PASSWORD}@db:5432/${POSTGRES_DB}",
        "SECRET_KEY": "${SECRET_KEY:?set SECRET_KEY}",
        "CORS_ORIGINS": "${CORS_ORIGINS:-[]}",
        "LOG_LEVEL": "${LOG_LEVEL:-INFO}",
    }
    features = packs.feature_flags(dict((project.stack or {}).get("backend") or {}))
    backend_env.update(_addon_env(features))
    image = "${REGISTRY:-local}/" + slug + "-COMPONENT:${IMAGE_TAG:-dev}"
    services["migrate"] = {
        "image": image.replace("COMPONENT", "backend"),
        "build": {"context": "../backend"},
        "command": packs.backend_pack(project).container_migrate,
        "environment": backend_env,
        "depends_on": {"db": {"condition": "service_healthy"}},
        "restart": "no",
        "networks": ["internal"],
        **hardening,
    }
    services["backend"] = {
        "image": image.replace("COMPONENT", "backend"),
        "build": {"context": "../backend"},
        "environment": backend_env,
        "depends_on": {
            "db": {"condition": "service_healthy"},
            "migrate": {"condition": "service_completed_successfully"},
        },
        "tmpfs": ["/tmp"],  # noqa: S108 - a tmpfs mount inside the container
        "restart": "unless-stopped",
        "networks": ["internal"],
        **hardening,
    }
    if "frontend" in found:
        fp = packs.frontend_pack(project)
        fe_env = fp.container_env("http://backend:8000")
        services["frontend"] = {
            "image": image.replace("COMPONENT", "frontend"),
            "build": {"context": "../frontend"},
            "ports": ["${PUBLIC_BIND:-127.0.0.1}:${PUBLIC_PORT:-8080}:" + str(fp.container_port)],
            **({"environment": fe_env} if fe_env else {}),
            "depends_on": {"backend": {"condition": "service_healthy"}},
            "tmpfs": list(fp.container_writable),
            "restart": "unless-stopped",
            "networks": ["internal"],
            **hardening,
        }
    else:
        services["backend"]["ports"] = ["${PUBLIC_BIND:-127.0.0.1}:${PUBLIC_PORT:-8080}:8000"]
    volumes: dict[str, Any] = {"db-data": {}}
    if features["redis"]:
        services["redis"] = {
            "image": "redis:7-alpine",
            # no persistence: queued jobs and cache entries are recreated after a restart
            "command": ["redis-server", "--save", "", "--appendonly", "no"],
            "healthcheck": {
                "test": ["CMD", "redis-cli", "ping"],
                "interval": "5s",
                "timeout": "3s",
                "retries": 20,
            },
            "restart": "unless-stopped",
            "networks": ["internal"],
            "security_opt": ["no-new-privileges:true"],
        }
        services["backend"]["depends_on"]["redis"] = {"condition": "service_healthy"}
    if features["jobs"]:
        services["worker"] = {
            "image": image.replace("COMPONENT", "backend"),
            "command": packs.backend_pack(project).worker_command,
            "environment": backend_env,
            "depends_on": {
                "db": {"condition": "service_healthy"},
                "redis": {"condition": "service_healthy"},
                "migrate": {"condition": "service_completed_successfully"},
            },
            "healthcheck": {"disable": True},  # the image's check probes the HTTP API
            "tmpfs": ["/tmp"],  # noqa: S108 - a tmpfs mount inside the container
            "restart": "unless-stopped",
            "networks": ["internal"],
            **hardening,
        }
    if features["storage"] == "local":
        volumes["uploads"] = {}
        services["backend"]["volumes"] = ["uploads:/app/var/uploads"]
        if "worker" in services:
            services["worker"]["volumes"] = ["uploads:/app/var/uploads"]
    return {
        "name": "${COMPOSE_PROJECT_NAME:-" + slug + "}",
        "services": services,
        "volumes": volumes,
        "networks": {"internal": {}},
    }


def _addon_env(features: dict[str, Any]) -> dict[str, str]:
    """Container settings of the backend add-ons; values come from the environment's config and secrets
    (config_set / secret_set) through the rendered env file."""
    env: dict[str, str] = {}
    if features["redis"]:
        env["REDIS_URL"] = "redis://redis:6379/0"
    if features["jobs"]:
        env["JOBS_EAGER"] = "${JOBS_EAGER:-false}"
    if features["cache"]:
        env["CACHE_DEFAULT_TTL"] = "${CACHE_DEFAULT_TTL:-300}"
    if features["email"]:
        env.update(
            {
                "EMAIL_BACKEND": "${EMAIL_BACKEND:-console}",
                "EMAIL_FROM": "${EMAIL_FROM:-no-reply@localhost}",
                "SMTP_HOST": "${SMTP_HOST:-localhost}",
                "SMTP_PORT": "${SMTP_PORT:-587}",
                "SMTP_USER": "${SMTP_USER:-}",
                "SMTP_PASSWORD": "${SMTP_PASSWORD:-}",
                "SMTP_STARTTLS": "${SMTP_STARTTLS:-true}",
            }
        )
    if features["storage"]:
        env.update(
            {
                "STORAGE_BACKEND": "${STORAGE_BACKEND:-" + features["storage"] + "}",
                "STORAGE_DIR": "/app/var/uploads",
                "S3_BUCKET": "${S3_BUCKET:-}",
                "S3_ENDPOINT_URL": "${S3_ENDPOINT_URL:-}",
                "S3_REGION": "${S3_REGION:-}",
                "AWS_ACCESS_KEY_ID": "${AWS_ACCESS_KEY_ID:-}",
                "AWS_SECRET_ACCESS_KEY": "${AWS_SECRET_ACCESS_KEY:-}",
            }
        )
    return env


def _compose_override(env: str) -> dict[str, Any]:
    prod = env == "prod"
    limits = {"deploy": {"resources": {"limits": {"cpus": "1.0" if prod else "0.5", "memory": "512M"}}}}
    over: dict[str, Any] = {
        "services": {"backend": {**limits, "restart": "always" if prod else "unless-stopped"}}
    }
    if prod:
        over["services"]["db"] = {"restart": "always"}
    return over


def _env_example(project: Project, env: str) -> str:
    name = db_name(project)
    return "\n".join(
        [
            f"# {env} environment for docker compose. Copy to {env}.env and fill in. Never commit the real file;",
            "# environment_* tools (Phase 7) manage these values from the encrypted secret store.",
            f"COMPOSE_PROJECT_NAME={project.slug}-{env}",
            f"ENVIRONMENT={env}",
            "REGISTRY=local",
            "IMAGE_TAG=dev",
            f"PUBLIC_PORT={ENV_PORTS.get(env, 8080)}",
            "PUBLIC_BIND=127.0.0.1",
            f"POSTGRES_USER={name}",
            f"POSTGRES_DB={name}",
            "POSTGRES_PASSWORD=",
            "SECRET_KEY=",
            'CORS_ORIGINS=["https://example.com"]',
            "",
        ]
    )


def _dump(doc: dict[str, Any], header: str) -> str:
    return header + str(yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, width=120))


def compose_generate(workspace: Workspace, project: Project, envs: list[str]) -> dict[str, Any]:
    found = require(project)
    bad = [e for e in envs if not re.fullmatch(r"[a-z][a-z0-9-]{1,20}", e)]
    if bad:
        raise SDLCError(f"invalid environment name(s): {bad}")
    head = (
        "# Generated by SDLC Forge. Base file; combine with an environment override, e.g.\n"
        "#   docker compose -f deploy/compose.yaml -f deploy/compose.staging.yaml "
        "--env-file deploy/env/staging.env up -d\n"
    )
    written = [
        workspace.write_text(
            workspace.project_path(project.slug, "deploy/compose.yaml"),
            _dump(_compose_base(project, found), head),
        ).path
    ]
    for env in envs:
        written.append(
            workspace.write_text(
                workspace.project_path(project.slug, f"deploy/compose.{env}.yaml"),
                _dump(_compose_override(env), f"# Generated by SDLC Forge: overrides for {env}.\n"),
            ).path
        )
        written.append(
            workspace.write_text(
                workspace.project_path(project.slug, f"deploy/env/{env}.env.example"),
                _env_example(project, env),
            ).path
        )
    gi = workspace.project_path(project.slug, "deploy/.gitignore")
    workspace.write_text(gi, "# Real environment files hold secrets\nenv/*.env\n")
    return {
        "files": [*written, workspace.relative(gi)],
        "services": list(_compose_base(project, found)["services"]),
        "environments": envs,
    }


async def compose_validate(
    workspace: Workspace, runner: Runner, project: Project, env: str
) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    base = root / "deploy" / "compose.yaml"
    override = root / "deploy" / f"compose.{env}.yaml"
    example = root / "deploy" / "env" / f"{env}.env.example"
    if not base.is_file() or not override.is_file():
        raise SDLCError(f"deploy/compose.yaml or deploy/compose.{env}.yaml is missing; run compose_generate")
    if shutil.which("docker") is None:
        raise SDLCError("the docker CLI is not installed")
    # Validate with placeholder values for the required secrets (no real secrets are read).
    probe = workspace.project_path(project.slug, f".sdlc/compose-{env}.env")
    text = example.read_text(encoding="utf-8").replace(
        "POSTGRES_PASSWORD=\n", "POSTGRES_PASSWORD=validate-only\n"
    )
    workspace.write_text(
        probe, text.replace("SECRET_KEY=\n", "SECRET_KEY=validate-only-0123456789abcdef0123456789\n")
    )
    res = await runner.run(
        [
            "docker",
            "compose",
            "-f",
            str(base),
            "-f",
            str(override),
            "--env-file",
            str(probe),
            "config",
            "--format",
            "json",
        ],
        cwd=root,
        timeout=120,
    )
    probe.unlink(missing_ok=True)
    if not res.ok:
        return {"ok": False, "error": (res.stderr or res.stdout).strip()[-800:]}
    cfg = json.loads(res.stdout)
    return {
        "ok": True,
        "env": env,
        "project_name": cfg.get("name"),
        "services": sorted(cfg.get("services", {})),
        "volumes": sorted(cfg.get("volumes", {}) or {}),
        "published_ports": sorted(
            {
                f"{p.get('host_ip', '')}:{p.get('published')}"
                for svc in cfg.get("services", {}).values()
                for p in svc.get("ports", [])
            }
        ),
    }


# ---- Helm chart ----------------------------------------------------------------------------------------

HELM_HELPERS = """{{- define "app.name" -}}{{ .Chart.Name }}{{- end -}}
{{- define "app.labels" -}}
app.kubernetes.io/name: {{ include "app.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
"""

HELM_DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ .Release.Name }}-COMP
  labels: {{- include "app.labels" . | nindent 4 }}
    app.kubernetes.io/component: COMP
spec:
  replicas: {{ .Values.COMP.replicas }}
  selector:
    matchLabels:
      app.kubernetes.io/instance: {{ .Release.Name }}
      app.kubernetes.io/component: COMP
  template:
    metadata:
      labels: {{- include "app.labels" . | nindent 8 }}
        app.kubernetes.io/component: COMP
    spec:
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: {{ .Values.COMP.uid }}
        runAsGroup: {{ .Values.COMP.uid }}
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: COMP
          image: "{{ .Values.COMP.image.repository }}:{{ .Values.COMP.image.tag | default .Chart.AppVersion }}"
          imagePullPolicy: {{ .Values.imagePullPolicy | default "IfNotPresent" }}
          ports: [{name: http, containerPort: PORT}]
          securityContext:
            allowPrivilegeEscalation: false
            readOnlyRootFilesystem: true
            capabilities: {drop: [ALL]}
ENVBLOCK          readinessProbe:
            httpGet: {path: READY, port: http}
            periodSeconds: 5
          livenessProbe:
            httpGet: {path: LIVE, port: http}
            periodSeconds: 15
          resources: {{- toYaml .Values.COMP.resources | nindent 12 }}
          volumeMounts: [{name: tmp, mountPath: /tmp}]
      volumes: [{name: tmp, emptyDir: {}}]
"""

BACKEND_ENV = """          env:
            - {name: ENVIRONMENT, value: {{ .Values.environment | quote }}}
            - {name: CORS_ORIGINS, value: {{ .Values.backend.corsOrigins | toJson | quote }}}
          envFrom:
            {{- with .Values.existingConfigMap }}
            - configMapRef: {name: {{ . }}}
            {{- end }}
            - secretRef: {name: {{ .Values.existingSecret }}}
"""

HELM_SERVICE = """apiVersion: v1
kind: Service
metadata:
  name: {{ .Release.Name }}-COMP
  labels: {{- include "app.labels" . | nindent 4 }}
spec:
  selector:
    app.kubernetes.io/instance: {{ .Release.Name }}
    app.kubernetes.io/component: COMP
  ports: [{name: http, port: PORT, targetPort: http}]
"""

HELM_MIGRATE = """apiVersion: batch/v1
kind: Job
metadata:
  name: {{ .Release.Name }}-migrate-{{ .Release.Revision }}
  annotations:
    "helm.sh/hook": pre-install,pre-upgrade
    "helm.sh/hook-delete-policy": before-hook-creation,hook-succeeded
spec:
  backoffLimit: 2
  template:
    metadata:
      labels:
        app.kubernetes.io/instance: {{ .Release.Name }}
        app.kubernetes.io/component: migrate
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext:
        runAsNonRoot: true
        runAsUser: {{ .Values.backend.uid }}
        runAsGroup: {{ .Values.backend.uid }}
        seccompProfile: {type: RuntimeDefault}
      containers:
        - name: migrate
          image: "{{ .Values.backend.image.repository }}:{{ .Values.backend.image.tag | default .Chart.AppVersion }}"
          imagePullPolicy: {{ .Values.imagePullPolicy | default "IfNotPresent" }}
          command: MIGRATE_COMMAND
          envFrom:
            {{- with .Values.existingConfigMap }}
            - configMapRef: {name: {{ . }}}
            {{- end }}
            - secretRef: {name: {{ .Values.existingSecret }}}
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: [ALL]}}
          volumeMounts: [{name: tmp, mountPath: /tmp}]
      volumes: [{name: tmp, emptyDir: {}}]
"""

# The frontend's nginx proxies /api to the host "backend"; publicService is the single entry point that a
# LoadBalancer or a port-forward targets when there is no ingress controller (e.g. a local cluster).
HELM_EXTRA_SERVICES = """{{- if .Values.backendServiceAlias }}
apiVersion: v1
kind: Service
metadata:
  name: backend
  labels: {{- include "app.labels" . | nindent 4 }}
spec:
  selector:
    app.kubernetes.io/instance: {{ .Release.Name }}
    app.kubernetes.io/component: backend
  ports: [{name: http, port: 8000, targetPort: http}]
{{- end }}
{{- if .Values.publicService.enabled }}
---
apiVersion: v1
kind: Service
metadata:
  name: public
  labels: {{- include "app.labels" . | nindent 4 }}
spec:
  type: {{ .Values.publicService.type }}
  selector:
    app.kubernetes.io/instance: {{ .Release.Name }}
    app.kubernetes.io/component: {{ .Values.publicService.target }}
  ports: [{name: http, port: {{ .Values.publicService.port }}, targetPort: http}]
{{- end }}
"""

HELM_INGRESS = """{{- if .Values.ingress.enabled }}
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: {{ .Release.Name }}
  labels: {{- include "app.labels" . | nindent 4 }}
  annotations: {{- toYaml .Values.ingress.annotations | nindent 4 }}
spec:
  ingressClassName: {{ .Values.ingress.className }}
  tls: [{hosts: [{{ .Values.ingress.host | quote }}], secretName: {{ .Values.ingress.tlsSecret }}}]
  rules:
    - host: {{ .Values.ingress.host | quote }}
      http:
        paths:
          - {path: /api, pathType: Prefix, backend: {service: {name: {{ .Release.Name }}-backend, port: {name: http}}}}
          - {path: /, pathType: Prefix, backend: {service: {name: {{ .Release.Name }}-FRONT, port: {name: http}}}}
{{- end }}
"""

HELM_HPA_PDB = """apiVersion: autoscaling/v2
kind: HorizontalPodAutoscaler
metadata:
  name: {{ .Release.Name }}-backend
spec:
  scaleTargetRef: {apiVersion: apps/v1, kind: Deployment, name: {{ .Release.Name }}-backend}
  minReplicas: {{ .Values.backend.replicas }}
  maxReplicas: {{ .Values.backend.maxReplicas }}
  metrics:
    - type: Resource
      resource: {name: cpu, target: {type: Utilization, averageUtilization: 70}}
---
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: {{ .Release.Name }}-backend
spec:
  minAvailable: 1
  selector:
    matchLabels: {app.kubernetes.io/instance: {{ .Release.Name }}, app.kubernetes.io/component: backend}
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: {{ .Release.Name }}-backend
spec:
  podSelector:
    matchLabels: {app.kubernetes.io/instance: {{ .Release.Name }}, app.kubernetes.io/component: backend}
  policyTypes: [Ingress]
  ingress:
    - ports: [{port: 8000}]
"""


def _helm_writable(deployment: str, paths: tuple[str, ...]) -> str:
    """The deployment template with one emptyDir per writable path (the root filesystem is read-only)."""
    names = ["tmp" if path == "/tmp" else f"writable-{i}" for i, path in enumerate(paths)]  # noqa: S108
    mounts = ", ".join(f"{{name: {n}, mountPath: {path}}}" for n, path in zip(names, paths, strict=True))
    volumes = ", ".join(f"{{name: {n}, emptyDir: {{}}}}" for n in names)
    return deployment.replace(
        "volumeMounts: [{name: tmp, mountPath: /tmp}]", f"volumeMounts: [{mounts}]"
    ).replace("volumes: [{name: tmp, emptyDir: {}}]", f"volumes: [{volumes}]")


def helm_generate(workspace: Workspace, project: Project, *, host: str) -> dict[str, Any]:
    found = require(project)
    if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
        raise SDLCError("host must be a DNS name like app.example.com")
    base = f"deploy/helm/{project.slug}"
    values: dict[str, Any] = {
        "environment": "prod",
        # Always on a local cluster that shares the Docker engine (a rebuilt tag must not run the node's
        # cached copy); IfNotPresent with a registry and immutable version tags
        "imagePullPolicy": "IfNotPresent",
        "existingSecret": f"{project.slug}-secrets",
        # optional ConfigMap with non-secret settings (the k8s provider's app-config)
        "existingConfigMap": "",
        "backendServiceAlias": True,
        "publicService": {
            "enabled": False,
            "type": "ClusterIP",
            "port": 8080,
            "target": "frontend" if "frontend" in found else "backend",
        },
        "backend": {
            "image": {"repository": f"REGISTRY/{project.slug}-backend", "tag": ""},
            "uid": 10001,
            "replicas": 2,
            "maxReplicas": 6,
            "corsOrigins": [f"https://{host}"],
            "resources": {
                "requests": {"cpu": "100m", "memory": "192Mi"},
                "limits": {"cpu": "1", "memory": "512Mi"},
            },
        },
        "ingress": {
            "enabled": True,
            "className": "nginx",
            "host": host,
            "tlsSecret": f"{project.slug}-tls",
            "annotations": {"cert-manager.io/cluster-issuer": "letsencrypt"},
        },
    }
    fp = packs.frontend_pack(project)
    if "frontend" in found:
        values["frontend"] = {
            "image": {"repository": f"REGISTRY/{project.slug}-frontend", "tag": ""},
            "uid": 101,
            "replicas": 2,
            "resources": fp.container_resources,
        }
    files = {
        f"{base}/Chart.yaml": yaml.safe_dump(
            {
                "apiVersion": "v2",
                "name": project.slug,
                "type": "application",
                "version": "0.1.0",
                "appVersion": project.version,
            },
            sort_keys=False,
        ),
        f"{base}/values.yaml": "# The database URL and SECRET_KEY come from the Secret named existingSecret\n"
        "# (keys DATABASE_URL, SECRET_KEY); environment tools create it in Phase 7.\n"
        + yaml.safe_dump(values, sort_keys=False),
        f"{base}/templates/_helpers.tpl": HELM_HELPERS,
        f"{base}/templates/backend.yaml": (
            HELM_DEPLOYMENT.replace("ENVBLOCK", BACKEND_ENV)
            .replace("COMP", "backend")
            .replace("PORT", "8000")
            .replace("READY", "/readyz")
            .replace("LIVE", "/healthz")
            + "---\n"
            + HELM_SERVICE.replace("COMP", "backend").replace("PORT", "8000")
        ),
        f"{base}/templates/migrate-job.yaml": HELM_MIGRATE.replace(
            "MIGRATE_COMMAND", json.dumps(packs.backend_pack(project).container_migrate)
        ),
        f"{base}/templates/scaling.yaml": HELM_HPA_PDB,
        f"{base}/templates/services-extra.yaml": HELM_EXTRA_SERVICES,
        f"{base}/templates/ingress.yaml": HELM_INGRESS.replace(
            "FRONT", "frontend" if "frontend" in found else "backend"
        ),
    }
    if "frontend" in found:
        fe_env = fp.container_env("http://{{ .Release.Name }}-backend:8000")
        env_block = "".join(
            ["          env:\n"]
            + [f"            - {{name: {k}, value: {json.dumps(v)}}}\n" for k, v in fe_env.items()]
        )
        files[f"{base}/templates/frontend.yaml"] = (
            _helm_writable(HELM_DEPLOYMENT, fp.container_writable)
            .replace("ENVBLOCK", env_block if fe_env else "")
            .replace("COMP", "frontend")
            .replace("PORT", str(fp.container_port))
            .replace("READY", fp.probe_paths[0])
            .replace("LIVE", fp.probe_paths[1])
            + "---\n"
            + HELM_SERVICE.replace("COMP", "frontend").replace("PORT", str(fp.container_port))
        )
    written = [
        workspace.write_text(workspace.project_path(project.slug, rel), text).path
        for rel, text in files.items()
    ]
    return {
        "chart": base,
        "files": written,
        "note": "Render and check it with `helm lint` / `helm template` (helm is not bundled). Set the image "
        "repositories (REGISTRY) and create the Secret before installing, or let a k8s environment with "
        "renderer=helm (env_k8s_configure) install it.",
    }


# ---- images ------------------------------------------------------------------------------------------


async def _docker_ready(runner: Runner, root: Path) -> None:
    if shutil.which("docker") is None:
        raise SDLCError("the docker CLI is not installed")
    res = await runner.run(["docker", "info", "--format", "{{.ServerVersion}}"], cwd=root, timeout=30)
    if not res.ok:
        raise SDLCError(
            "Docker Engine is not running: start Docker Desktop (or the docker service) and try again"
        )


async def _commit_sha(runner: Runner, root: Path) -> str | None:
    if not (root / ".git").exists():
        return None
    res = await runner.run(["git", "rev-parse", "HEAD"], cwd=root, timeout=30)
    return res.stdout.strip() if res.ok else None


async def source_tree(runner: Runner, root: Path, rev: str, component: str) -> str | None:
    """Git tree id of a component folder at a revision: equal ids mean identical source."""
    if not (root / ".git").exists():
        return None
    res = await runner.run(["git", "rev-parse", f"{rev}:{component}"], cwd=root, timeout=30)
    return res.stdout.strip() if res.ok else None


async def image_build(
    s: Session,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    *,
    component: str,
    version: str | None,
    registry: str,
) -> dict[str, Any]:
    found = require(project)
    if component not in found:
        raise SDLCError(f"{component} is not scaffolded")
    if not _REGISTRY_RE.match(registry):
        raise SDLCError("registry must look like ghcr.io/owner or registry.example.com:5000/team, or 'local'")
    version = version or project.version
    if not re.fullmatch(r"[\w.-]{1,64}", version):
        raise SDLCError("version must be a tag like 1.2.0 or 1.2.0-rc.1")
    root = workspace.project_dir(project.slug)
    await _docker_ready(runner, root)
    image = f"{registry}/{project.slug}-{component}:{version}"
    sha = await _commit_sha(runner, root)
    labels = {
        "org.opencontainers.image.title": f"{project.slug}-{component}",
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.created": datetime.now(UTC).isoformat(timespec="seconds"),
        **({"org.opencontainers.image.revision": sha} if sha else {}),
    }
    args = ["docker", "build", "--pull", "-t", image]
    for k, v in labels.items():
        args += ["--label", f"{k}={v}"]
    args.append(component)
    res = await runner.run(args, cwd=root, timeout=3600)
    build = Build(
        project_id=project.id,
        component=component,
        version=version,
        image=image,
        commit_sha=sha,
        labels=labels,
        status="built" if res.ok else "failed",
    )
    if res.ok:
        info = await runner.run(
            ["docker", "image", "inspect", image, "--format", "{{.Id}} {{.Size}}"], cwd=root, timeout=60
        )
        parts = info.stdout.split()
        if len(parts) == 2:
            build.image_id, build.size_bytes = parts[0], int(parts[1])
    s.add(build)
    s.flush()
    out = {"ok": res.ok, **to_dict(build)}
    if not res.ok:
        out["output_tail"] = (res.stdout + res.stderr).strip().splitlines()[-25:]
    return out


async def image_push(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, build_id: str
) -> dict[str, Any]:
    build = s.get(Build, build_id)
    if build is None or build.project_id != project.id:
        raise SDLCError(f"build {build_id} not found")
    if build.image.startswith("local/"):
        raise SDLCError(
            "this image was built for the 'local' registry; rebuild with registry=<your registry>"
        )
    root = workspace.project_dir(project.slug)
    await _docker_ready(runner, root)
    res = await runner.run(["docker", "push", build.image], cwd=root, timeout=3600, confirmed=True)
    if not res.ok:
        return {"ok": False, "output_tail": (res.stdout + res.stderr).strip().splitlines()[-15:]}
    info = await runner.run(
        ["docker", "image", "inspect", build.image, "--format", "{{json .RepoDigests}}"], cwd=root, timeout=60
    )
    digests = json.loads(info.stdout or "[]") if info.ok else []
    build.repo_digest = digests[0] if digests else None
    build.status = "pushed"
    s.flush()
    return {"ok": True, **to_dict(build)}


def builds(s: Session, project: Project, component: str | None) -> list[dict[str, Any]]:
    stmt = select(Build).where(Build.project_id == project.id)
    if component:
        stmt = stmt.where(Build.component == component)
    return [to_dict(b) for b in s.scalars(stmt.order_by(Build.created_at.desc()).limit(50))]
