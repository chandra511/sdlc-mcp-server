"""CI/CD: pipeline generation (GitHub Actions, GitLab CI), validation, local pipeline runs, deploy strategies."""

from __future__ import annotations

import json
import re
import shutil
import time
from typing import Any

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project
from sdlc_forge.services import containers, packs
from sdlc_forge.services import findings as fnd

PY = "3.11"
NODE = "22"
STRATEGIES = ("recreate", "rolling", "blue-green", "canary")


def _gh_backend(project: Project) -> dict[str, Any]:
    return {
        "name": "Backend: lint, types, tests",
        "runs-on": "ubuntu-latest",
        "defaults": {"run": {"working-directory": "backend"}},
        "services": {
            "postgres": {
                "image": "postgres:16-alpine",
                "env": {"POSTGRES_USER": "ci", "POSTGRES_PASSWORD": "ci", "POSTGRES_DB": "ci"},
                "ports": ["5432:5432"],
                "options": "--health-cmd pg_isready --health-interval 5s --health-timeout 3s --health-retries 20",
            }
        },
        "env": {"TEST_DATABASE_URL": "postgresql+psycopg://ci:ci@localhost:5432/ci", "ENVIRONMENT": "test"},
        "steps": [
            {"uses": "actions/checkout@v4"},
            {"uses": "actions/setup-python@v5", "with": {"python-version": PY, "cache": "pip"}},
            {"run": "python -m pip install --upgrade pip setuptools && pip install -e '.[dev]'"},
            {"name": "Lint", "run": "ruff check ."},
            {"name": "Type-check", "run": "mypy app"},
            {"name": "Migrations apply cleanly", "run": packs.backend_pack(project).ci_migrate},
            {
                "name": "Tests with coverage",
                "run": "pytest --junitxml=junit.xml --cov=app --cov-report=xml --cov-fail-under=80",
            },
            {
                "uses": "actions/upload-artifact@v4",
                "if": "always()",
                "with": {"name": "backend-test-results", "path": "backend/junit.xml\nbackend/coverage.xml"},
            },
        ],
    }


def _gh_frontend() -> dict[str, Any]:
    return {
        "name": "Frontend: lint, types, tests, build",
        "runs-on": "ubuntu-latest",
        "defaults": {"run": {"working-directory": "frontend"}},
        "steps": [
            {"uses": "actions/checkout@v4"},
            {
                "uses": "actions/setup-node@v4",
                "with": {
                    "node-version": NODE,
                    "cache": "npm",
                    "cache-dependency-path": "frontend/package-lock.json",
                },
            },
            {"run": "npm ci --no-audit --no-fund"},
            {"name": "Lint", "run": "npm run lint"},
            {"name": "Type-check", "run": "npm run typecheck"},
            {"name": "Unit tests", "run": "npm test"},
            {"name": "Build", "run": "npm run build"},
        ],
    }


def _gh_e2e() -> dict[str, Any]:
    return {
        "name": "End-to-end (Playwright)",
        "runs-on": "ubuntu-latest",
        "needs": ["backend", "frontend"],
        "steps": [
            {"uses": "actions/checkout@v4"},
            {"uses": "actions/setup-python@v5", "with": {"python-version": PY, "cache": "pip"}},
            {
                "uses": "actions/setup-node@v4",
                "with": {
                    "node-version": NODE,
                    "cache": "npm",
                    "cache-dependency-path": "frontend/package-lock.json",
                },
            },
            {
                "name": "Backend venv",
                "working-directory": "backend",
                "run": "python -m venv .venv && .venv/bin/python -m pip install -e '.[dev]'",
            },
            {
                "name": "Frontend deps",
                "working-directory": "frontend",
                "run": "npm ci --no-audit --no-fund && npx playwright install --with-deps chromium",
            },
            {"name": "E2E", "working-directory": "frontend", "run": "npx playwright test"},
            {
                "uses": "actions/upload-artifact@v4",
                "if": "failure()",
                "with": {"name": "playwright-report", "path": "frontend/playwright-report"},
            },
        ],
    }


def _gh_security(has_frontend: bool) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [
        {"uses": "actions/checkout@v4", "with": {"fetch-depth": 0}},
        {
            "name": "Secret scan (full history)",
            "uses": "gitleaks/gitleaks-action@v2",
            "env": {"GITHUB_TOKEN": "${{ secrets.GITHUB_TOKEN }}"},
        },
        {"uses": "actions/setup-python@v5", "with": {"python-version": PY}},
        {
            "name": "Python dependencies and SAST",
            "working-directory": "backend",
            "run": "python -m pip install --upgrade pip setuptools && pip install -e '.[dev]' && "
            "pip-audit --skip-editable && bandit -r app -q",
        },
    ]
    if has_frontend:
        steps += [
            {"uses": "actions/setup-node@v4", "with": {"node-version": NODE}},
            {
                "name": "npm audit",
                "working-directory": "frontend",
                "run": "npm ci --no-audit --no-fund && npm audit --audit-level=high",
            },
        ]
    return {"name": "Security scans", "runs-on": "ubuntu-latest", "steps": steps}


def _gh_images(components: list[str], slug: str) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [
        {"uses": "actions/checkout@v4"},
        {"uses": "docker/setup-buildx-action@v3"},
        {
            "uses": "docker/login-action@v3",
            "with": {
                "registry": "ghcr.io",
                "username": "${{ github.actor }}",
                "password": "${{ secrets.GITHUB_TOKEN }}",
            },
        },
    ]
    for c in components:
        image = "ghcr.io/${{ github.repository_owner }}/" + f"{slug}-{c}"
        steps += [
            {
                "name": f"Build {c}",
                "uses": "docker/build-push-action@v6",
                "with": {
                    "context": c,
                    "load": True,
                    "tags": f"{image}:${{{{ github.sha }}}}",
                    "labels": "org.opencontainers.image.revision=${{ github.sha }}",
                },
            },
            {
                "name": f"Scan {c} image",
                "uses": "aquasecurity/trivy-action@0.28.0",
                "with": {
                    "image-ref": f"{image}:${{{{ github.sha }}}}",
                    "severity": "CRITICAL,HIGH",
                    "exit-code": "1",
                    "ignore-unfixed": True,
                },
            },
            {
                "name": f"Push {c}",
                "if": "github.ref == 'refs/heads/main'",
                "run": f"docker push {image}:${{{{ github.sha }}}}",
            },
        ]
    return {
        "name": "Build, scan and push images",
        "runs-on": "ubuntu-latest",
        "needs": ["backend", "security"] + (["frontend", "e2e"] if "frontend" in components else []),
        "permissions": {"contents": "read", "packages": "write"},
        "steps": steps,
    }


def _gh_deploy(env: str, needs: str) -> dict[str, Any]:
    return {
        "name": f"Deploy to {env}",
        "runs-on": "ubuntu-latest",
        "needs": [needs],
        "if": "github.ref == 'refs/heads/main'",
        "environment": {"name": "production" if env == "prod" else env},
        "concurrency": {"group": f"deploy-{env}", "cancel-in-progress": False},
        "steps": [
            {"uses": "actions/checkout@v4"},
            {
                "name": f"Deploy {env}",
                "run": f"echo 'Deploy image tag ${{{{ github.sha }}}} to {env}: configure the deploy provider "
                f"(environment tools, Phase 7) and replace this step.'",
            },
        ],
    }


def github_workflow(project: Project) -> dict[str, Any]:
    comps = containers.require(project)
    jobs: dict[str, Any] = {"backend": _gh_backend(project)}
    if "frontend" in comps:
        jobs["frontend"] = _gh_frontend()
        jobs["e2e"] = _gh_e2e()
    jobs["security"] = _gh_security("frontend" in comps)
    jobs["images"] = _gh_images(comps, project.slug)
    jobs["deploy-staging"] = _gh_deploy("staging", "images")
    jobs["deploy-prod"] = _gh_deploy("prod", "deploy-staging")
    return {
        "name": "CI/CD",
        "on": {
            "push": {"branches": ["main"]},
            "pull_request": {"branches": ["main"]},
            "workflow_dispatch": None,
        },
        "permissions": {"contents": "read"},
        "concurrency": {"group": "ci-${{ github.ref }}", "cancel-in-progress": True},
        "jobs": jobs,
    }


def gitlab_pipeline(project: Project) -> dict[str, Any]:
    comps = containers.require(project)
    doc: dict[str, Any] = {
        "stages": ["check", "test", "security", "build", "deploy"],
        "variables": {"PIP_CACHE_DIR": "$CI_PROJECT_DIR/.cache/pip"},
        "backend:check": {
            "stage": "check",
            "image": f"python:{PY}-slim",
            "before_script": [
                "cd backend",
                "pip install --upgrade pip setuptools",
                "pip install -e '.[dev]'",
            ],
            "script": ["ruff check .", "mypy app"],
        },
        "backend:test": {
            "stage": "test",
            "image": f"python:{PY}-slim",
            "services": ["postgres:16-alpine"],
            "variables": {
                "POSTGRES_USER": "ci",
                "POSTGRES_PASSWORD": "ci",
                "POSTGRES_DB": "ci",
                "TEST_DATABASE_URL": "postgresql+psycopg://ci:ci@postgres:5432/ci",
                "ENVIRONMENT": "test",
            },
            "before_script": ["cd backend", "pip install -e '.[dev]'"],
            "script": [
                packs.backend_pack(project).ci_migrate,
                "pytest --junitxml=junit.xml --cov=app --cov-report=xml --cov-fail-under=80",
            ],
            "artifacts": {"when": "always", "reports": {"junit": "backend/junit.xml"}},
        },
        "security:python": {
            "stage": "security",
            "image": f"python:{PY}-slim",
            "script": [
                "cd backend",
                "pip install --upgrade pip setuptools",
                "pip install -e '.[dev]'",
                "pip-audit --skip-editable",
                "bandit -r app -q",
            ],
        },
        "security:secrets": {
            "stage": "security",
            "image": {"name": "zricethezav/gitleaks:v8.21.2", "entrypoint": [""]},
            "script": ["gitleaks detect --source . --no-banner"],
        },
    }
    if "frontend" in comps:
        doc["frontend:check"] = {
            "stage": "check",
            "image": f"node:{NODE}",
            "script": [
                "cd frontend",
                "npm ci --no-audit --no-fund",
                "npm run lint",
                "npm run typecheck",
                "npm test",
                "npm run build",
            ],
        }
        doc["security:npm"] = {
            "stage": "security",
            "image": f"node:{NODE}",
            "script": ["cd frontend", "npm ci --no-audit --no-fund", "npm audit --audit-level=high"],
        }
    for c in comps:
        doc[f"build:{c}"] = {
            "stage": "build",
            "image": "docker:27",
            "services": ["docker:27-dind"],
            "rules": [{"if": "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH"}],
            "script": [
                "docker login -u $CI_REGISTRY_USER -p $CI_REGISTRY_PASSWORD $CI_REGISTRY",
                f"docker build -t $CI_REGISTRY_IMAGE/{c}:$CI_COMMIT_SHA {c}",
                f"docker push $CI_REGISTRY_IMAGE/{c}:$CI_COMMIT_SHA",
            ],
        }
    for env in ("staging", "prod"):
        doc[f"deploy:{env}"] = {
            "stage": "deploy",
            "environment": {"name": env},
            "rules": [
                {
                    "if": "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH",
                    "when": "manual" if env == "prod" else "on_success",
                }
            ],
            "script": [f"echo 'Configure the {env} deploy provider (Phase 7) and replace this.'"],
        }
    return doc


HEADER = "# Generated by SDLC Forge from the project's stack. Regenerate with ci_generate.\n"


def generate(workspace: Workspace, project: Project, provider: str) -> dict[str, Any]:
    if provider == "github-actions":
        doc = github_workflow(project)
        text = HEADER + yaml.safe_dump(doc, sort_keys=False, width=120).replace("'on':", "on:", 1)
        res = workspace.write_text(workspace.project_path(project.slug, ".github/workflows/ci.yml"), text)
    elif provider == "gitlab":
        doc = gitlab_pipeline(project)
        res = workspace.write_text(
            workspace.project_path(project.slug, ".gitlab-ci.yml"),
            HEADER + yaml.safe_dump(doc, sort_keys=False, width=120),
        )
    else:
        raise SDLCError("provider must be github-actions or gitlab")
    jobs = [k for k in doc if k not in ("stages", "variables")] if provider == "gitlab" else list(doc["jobs"])
    return {
        "file": res.path,
        "provider": provider,
        "jobs": jobs,
        "setup_needed": [
            "GitHub: create environments 'staging' and 'production' (Settings -> Environments) and add "
            "required reviewers to 'production' so prod deploys wait for approval",
            "Protect main (branch_protection_recommendations)",
        ]
        if provider == "github-actions"
        else ["GitLab: protect the default branch and the prod environment"],
    }


# ---- validation ------------------------------------------------------------------------------------

_EXPR = re.compile(r"\$\{\{(.*?)\}\}")


def _validate_github(doc: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []

    def add(sev: str, where: str, msg: str) -> None:
        issues.append({"severity": sev, "where": where, "message": msg})

    raw: dict[Any, Any] = doc
    on = raw.get("on", raw.get(True))  # YAML 1.1 reads a bare `on` key as True
    if not on:
        add("error", "workflow", "missing 'on' triggers")
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        add("error", "workflow", "missing 'jobs'")
        return issues
    if "permissions" not in doc and not all("permissions" in j for j in jobs.values()):
        add("warning", "workflow", "no 'permissions': the token gets broad default rights")
    for name, job in jobs.items():
        where = f"jobs.{name}"
        if not re.fullmatch(r"[A-Za-z_][\w-]*", name):
            add(
                "error",
                where,
                "job ids must start with a letter or _ and contain only letters, digits, - and _",
            )
        if "uses" in job:
            continue
        if "runs-on" not in job:
            add("error", where, "missing runs-on")
        for dep in [job["needs"]] if isinstance(job.get("needs"), str) else job.get("needs") or []:
            if dep not in jobs:
                add("error", where, f"needs unknown job {dep!r}")
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps:
            add("error", where, "missing steps")
            continue
        for i, step in enumerate(steps):
            sw = f"{where}.steps[{i}]"
            if ("uses" in step) == ("run" in step):
                add("error", sw, "a step needs exactly one of 'uses' or 'run'")
            uses = step.get("uses")
            if isinstance(uses, str) and not uses.startswith(("./", "docker://")) and "@" not in uses:
                add("error", sw, f"action {uses!r} is not pinned to a version (use owner/action@v4 or a SHA)")
            if isinstance(uses, str) and uses.endswith(("@main", "@master")):
                add("warning", sw, f"action {uses!r} follows a moving branch; pin a tag or SHA")
    text = json.dumps(doc)
    for m in _EXPR.finditer(text):
        expr = m.group(1)
        if expr.count("(") != expr.count(")") or expr.count("'") % 2:
            add("error", "expression", f"unbalanced expression: ${{{{{expr}}}}}")
    if "pull_request_target" in json.dumps(on):
        add("warning", "workflow", "pull_request_target runs with secrets on untrusted code; avoid it")
    return issues


def _validate_gitlab(doc: dict[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    stages = doc.get("stages") or ["build", "test", "deploy"]
    reserved = {"stages", "variables", "default", "include", "workflow", "image", "services", "cache"}
    jobs = {
        k: v for k, v in doc.items() if k not in reserved and not k.startswith(".") and isinstance(v, dict)
    }
    for name, job in jobs.items():
        if "script" not in job and "trigger" not in job:
            issues.append({"severity": "error", "where": name, "message": "missing script"})
        if job.get("stage", "test") not in stages:
            issues.append(
                {"severity": "error", "where": name, "message": f"unknown stage {job.get('stage')!r}"}
            )
        for dep in job.get("needs") or []:
            dep_name = dep if isinstance(dep, str) else dep.get("job")
            if dep_name not in jobs:
                issues.append(
                    {"severity": "error", "where": name, "message": f"needs unknown job {dep_name!r}"}
                )
    return issues


async def validate(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    results: dict[str, Any] = {}
    gh = (
        sorted((root / ".github" / "workflows").glob("*.y*ml"))
        if (root / ".github" / "workflows").is_dir()
        else []
    )
    gl = root / ".gitlab-ci.yml"
    if not gh and not gl.is_file():
        raise SDLCError("no pipeline found; run ci_generate")
    for path in gh + ([gl] if gl.is_file() else []):
        rel = path.relative_to(root).as_posix()
        try:
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            results[rel] = {
                "ok": False,
                "issues": [{"severity": "error", "where": "yaml", "message": str(exc)}],
            }
            continue
        issues = _validate_github(doc) if path.suffix and ".github" in rel else _validate_gitlab(doc)
        entry: dict[str, Any] = {
            "ok": not [i for i in issues if i["severity"] == "error"],
            "issues": issues,
            "validator": "built-in",
        }
        if ".github" in rel and shutil.which("actionlint"):
            res = await runner.run(["actionlint", "-no-color", str(path)], cwd=root, timeout=120)
            entry["validator"] = "built-in + actionlint"
            entry["actionlint"] = res.stdout.strip().splitlines()[:50]
            entry["ok"] = entry["ok"] and res.ok
        elif ".github" in rel:
            entry["note"] = "actionlint is not installed; only the built-in structural checks ran"
        results[rel] = entry
    return {"ok": all(r["ok"] for r in results.values()), "files": results}


# ---- local pipeline -------------------------------------------------------------------------------------

STAGES = ("dockerfile", "lint", "typecheck", "test", "security", "images")


async def run_local(
    s: Session,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    *,
    stages: list[str],
    threshold: str,
    stop_on_failure: bool,
) -> dict[str, Any]:
    from sdlc_forge.services import quality, security, testing

    unknown = [x for x in stages if x not in STAGES]
    if unknown:
        raise SDLCError(f"unknown stage(s) {unknown}; stages: {', '.join(STAGES)}")
    _ = procs
    results: list[dict[str, Any]] = []
    started = time.perf_counter()
    for stage in [x for x in STAGES if x in stages]:
        t = time.perf_counter()
        detail: Any
        try:
            if stage == "dockerfile":
                r = containers.dockerfile_check(s, workspace, project)
                ok = all(v.get("ok") for k, v in r.items() if k in containers.COMPONENTS)
                detail = {k: len(v.get("issues", [])) for k, v in r.items() if k in containers.COMPONENTS}
            elif stage == "lint":
                r = await quality.lint(s, workspace, runner, project, target="all", fix=False)
                ok = all(v.get("ok") for v in r.values())
                detail = {k: v.get("errors") for k, v in r.items()}
            elif stage == "typecheck":
                r = await quality.typecheck(s, workspace, runner, project, target="all")
                ok = all(v.get("ok") for v in r.values())
                detail = {k: v.get("errors") for k, v in r.items()}
            elif stage == "test":
                r = await testing.run_tests(s, workspace, runner, project, kind="all", coverage=True)
                ok = bool(r.get("ok"))
                detail = {
                    k: (v.get("results") or {}).get("passed") for k, v in r.items() if isinstance(v, dict)
                }
            elif stage == "security":
                a = await security.sast(s, workspace, runner, project)
                b = await security.dependency_audit(
                    s, workspace, runner, project, target="all", threshold=threshold
                )
                c = await security.secret_scan(s, workspace, runner, project)
                ok = a["ok"] and all(v.get("ok") for v in b.values()) and c["ok"]
                detail = {
                    "sast": a.get("high_or_worse"),
                    "vulnerabilities": {k: v.get("blocking") for k, v in b.items()},
                    "secrets": c.get("blocking"),
                }
            else:  # images
                built = []
                for comp in containers.surfaces(project):
                    built.append(
                        await containers.image_build(
                            s, workspace, runner, project, component=comp, version=None, registry="local"
                        )
                    )
                ok = all(b["ok"] for b in built)
                detail = {b["component"]: b.get("image_id") for b in built}
        except SDLCError as exc:
            ok, detail = False, {"error": str(exc)}
        results.append(
            {"stage": stage, "ok": ok, "seconds": round(time.perf_counter() - t, 1), "detail": detail}
        )
        if not ok and stop_on_failure:
            break
    ok = all(r["ok"] for r in results) and len(results) == len([x for x in STAGES if x in stages])
    fnd.record_scan(
        s,
        project,
        category="pipeline",
        tool="ci_run_local",
        target="repo",
        ok=ok,
        summary={"stages": results},
        findings=None,
    )
    return {"ok": ok, "seconds": round(time.perf_counter() - started, 1), "stages": results}


def strategy_set(
    s: Session,
    project: Project,
    env: str,
    strategy: str,
    *,
    canary_weight: int = 20,
    canary_max_error_ratio: float = 0.05,
) -> dict[str, Any]:
    if strategy not in STRATEGIES:
        raise SDLCError(f"strategy must be one of {', '.join(STRATEGIES)}")
    if not 1 <= canary_weight <= 50 or not 0 <= canary_max_error_ratio < 1:
        raise SDLCError("canary_weight is 1-50 (percent) and canary_max_error_ratio 0-1")
    e = s.scalar(select(Environment).where(Environment.project_id == project.id, Environment.name == env))
    if e is None:
        raise SDLCError(f"no environment {env!r}")
    cfg = dict(e.config or {})
    cfg["deploy_strategy"] = strategy
    if strategy == "canary":
        cfg["canary_settings"] = {"weight": canary_weight, "max_error_ratio": canary_max_error_ratio}
    e.config = cfg
    s.flush()
    notes = {
        "recreate": "Stops the old version before starting the new one: short downtime, simplest.",
        "rolling": "Replaces instances a few at a time; old and new versions run side by side briefly.",
        "blue-green": "Starts the new version beside the old one and switches traffic when healthy; instant rollback.",
        "canary": "Sends a small share of traffic to the new version first; needs metrics to judge it.",
    }
    support = {
        "compose": ("recreate", "blue-green"),
        "ssh-vm": ("recreate", "blue-green"),
        "k8s": ("rolling", "blue-green", "canary"),
    }.get(e.provider, (strategy,))
    out: dict[str, Any] = {
        "env": env,
        "strategy": strategy,
        "meaning": notes[strategy],
        "provider": e.provider,
        "carried_out": strategy in support,
        "note": f"deploy carries this out on {e.provider}"
        if strategy in support
        else f"the {e.provider} provider supports {', '.join(support)}; deploy falls back to {support[0]}",
    }
    if strategy == "canary":
        out["canary"] = cfg["canary_settings"]
    if strategy == "blue-green":
        out["migrations"] = (
            "both versions share one database while the old color stays ready: migrations must be backward "
            "compatible (expand, deploy, contract later)"
        )
    return out
