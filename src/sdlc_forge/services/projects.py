"""Projects: creation (workspace folder, git, manifest, default environments), status dashboard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace, slugify, validate_slug
from sdlc_forge.db.models import (
    Environment,
    GateEvaluation,
    Project,
    Requirement,
    Risk,
    Sprint,
    Stakeholder,
    Task,
    UserStory,
)
from sdlc_forge.services.common import PHASES, get_project, to_dict

__all__ = ["PHASES", "STACK_PRESETS", "create_project", "list_projects", "project_summary", "status"]

DEFAULT_ENVIRONMENTS = (
    # name, protected, promotion_order
    ("dev", False, 0),
    ("staging", False, 1),
    ("prod", True, 2),
)

STACK_PRESETS: dict[str, dict[str, Any]] = {
    "fastapi-react-postgres": {
        "description": "FastAPI + SQLAlchemy 2.0 + Alembic + PostgreSQL backend, "
        "React + Vite + TypeScript frontend",
        "backend": {
            "framework": "fastapi",
            "language": "python",
            "orm": "sqlalchemy",
            "migrations": "alembic",
        },
        "frontend": {"framework": "react", "bundler": "vite", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "planned (Phase 3-4)",
    },
    "fastapi-postgres-api": {
        "description": "API-only: FastAPI + SQLAlchemy 2.0 + Alembic + PostgreSQL",
        "backend": {
            "framework": "fastapi",
            "language": "python",
            "orm": "sqlalchemy",
            "migrations": "alembic",
        },
        "frontend": None,
        "database": {"engine": "postgresql"},
        "status": "planned (Phase 3)",
    },
    "django-react-postgres": {
        "description": "Django 5 + Django REST framework + PostgreSQL backend (Django migrations), "
        "React + Vite + TypeScript frontend",
        "backend": {
            "framework": "django",
            "language": "python",
            "orm": "django",
            "migrations": "django",
        },
        "frontend": {"framework": "react", "bundler": "vite", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "available (stack pack: django)",
    },
    "django-postgres-api": {
        "description": "API-only: Django 5 + Django REST framework + PostgreSQL (Django migrations)",
        "backend": {
            "framework": "django",
            "language": "python",
            "orm": "django",
            "migrations": "django",
        },
        "frontend": None,
        "database": {"engine": "postgresql"},
        "status": "available (stack pack: django)",
    },
    "express-react-postgres": {
        "description": "Express 5 + TypeScript + Knex + PostgreSQL backend (Knex migrations), "
        "React + Vite + TypeScript frontend",
        "backend": {
            "framework": "express",
            "language": "typescript",
            "orm": "knex",
            "migrations": "knex",
        },
        "frontend": {"framework": "react", "bundler": "vite", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "available (stack pack: express)",
    },
    "express-postgres-api": {
        "description": "API-only: Express 5 + TypeScript + Knex + PostgreSQL (Knex migrations)",
        "backend": {
            "framework": "express",
            "language": "typescript",
            "orm": "knex",
            "migrations": "knex",
        },
        "frontend": None,
        "database": {"engine": "postgresql"},
        "status": "available (stack pack: express)",
    },
    "fastapi-nextjs-postgres": {
        "description": "FastAPI + SQLAlchemy 2.0 + Alembic + PostgreSQL backend, "
        "Next.js (App Router) + TypeScript frontend",
        "backend": {
            "framework": "fastapi",
            "language": "python",
            "orm": "sqlalchemy",
            "migrations": "alembic",
        },
        "frontend": {"framework": "nextjs", "router": "app", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "available (stack packs: fastapi, nextjs)",
    },
    "django-nextjs-postgres": {
        "description": "Django 5 + Django REST framework + PostgreSQL backend (Django migrations), "
        "Next.js (App Router) + TypeScript frontend",
        "backend": {
            "framework": "django",
            "language": "python",
            "orm": "django",
            "migrations": "django",
        },
        "frontend": {"framework": "nextjs", "router": "app", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "available (stack packs: django, nextjs)",
    },
    "express-nextjs-postgres": {
        "description": "Express 5 + TypeScript + Knex + PostgreSQL backend (Knex migrations), "
        "Next.js (App Router) + TypeScript frontend",
        "backend": {
            "framework": "express",
            "language": "typescript",
            "orm": "knex",
            "migrations": "knex",
        },
        "frontend": {"framework": "nextjs", "router": "app", "language": "typescript"},
        "database": {"engine": "postgresql"},
        "status": "available (stack packs: express, nextjs)",
    },
}
DEFAULT_PRESET = "fastapi-react-postgres"

PROJECT_GITIGNORE = """\
# Python
__pycache__/
*.py[cod]
.venv/
.pytest_cache/
.mypy_cache/
.ruff_cache/
.coverage
htmlcov/
# Node
node_modules/
dist/
coverage/
# Secrets and local env files (never commit)
.env
.env.*
!.env.example
# Database dumps, exports and build outputs (may contain data)
.sdlc/backups/
.sdlc/exports/
.sdlc/docs/
*.dump
site/
handover/*.zip
deploy/observability/alertmanager/*/secrets/
.sdlc/reports/dast/
.sdlc/ship/
# OS / editors
.DS_Store
Thumbs.db
.idea/
.vscode/
"""

SENSITIVE_IGNORES = (
    ".sdlc/backups/",
    ".sdlc/exports/",
    ".sdlc/docs/",
    "*.dump",
    "site/",
    "handover/*.zip",
    "deploy/observability/alertmanager/*/secrets/",
    ".sdlc/reports/dast/",
    ".sdlc/ship/",
)


def ensure_ignored(root: Path) -> list[str]:
    """Add the data-bearing paths to an existing project .gitignore (projects created before they were in the
    template). Returns what was added."""
    gi = root / ".gitignore"
    text = gi.read_text(encoding="utf-8") if gi.is_file() else ""
    have = {line.strip() for line in text.splitlines()}
    add = [x for x in SENSITIVE_IGNORES if x not in have]
    if add:
        block = "# Database dumps, exports and build outputs (may contain data)\n" + "\n".join(add) + "\n"
        sep = "" if not text or text.endswith("\n") else "\n"
        gi.write_text(text + sep + block, encoding="utf-8")
    return add


def manifest(project: Project) -> dict[str, Any]:
    return {
        "sdlc_forge": 1,
        "project": {"slug": project.slug, "name": project.name, "methodology": project.methodology},
        "stack": project.stack,
        "environments": [
            {
                "name": e.name,
                "provider": e.provider,
                "protected": e.protected,
                "promotion_order": e.promotion_order,
            }
            for e in project.environments
        ],
        "branch_strategy": "github-flow",
        "gates": {"overrides": {}},
        "scripts": {},
    }


def project_summary(project: Project) -> dict[str, Any]:
    d = to_dict(project, exclude=())
    d["environments"] = [to_dict(e) for e in project.environments]
    return d


async def create_project(
    s: Session,
    workspace: Workspace,
    runner: Any,
    *,
    name: str,
    description: str,
    vision: str,
    methodology: str,
    stack_preset: str,
    slug: str | None,
    init_git: bool,
) -> dict[str, Any]:
    slug = validate_slug(slug) if slug else slugify(name)
    if s.scalar(select(Project).where(Project.slug == slug)) is not None:
        raise SDLCError(f"a project with slug {slug!r} already exists")
    if stack_preset not in STACK_PRESETS:
        raise SDLCError(f"unknown stack preset {stack_preset!r}; available: {', '.join(STACK_PRESETS)}")
    root = workspace.project_dir(slug)
    if root.exists() and any(root.iterdir()):
        raise SDLCError(f"folder {workspace.relative(root)} already exists and is not empty")

    preset = {k: v for k, v in STACK_PRESETS[stack_preset].items() if k not in ("description", "status")}
    project = Project(
        slug=slug,
        name=name.strip(),
        description=description.strip(),
        vision=vision.strip(),
        methodology=methodology,
        phase="inception",
        stack={"preset": stack_preset, **preset},
    )
    for env_name, protected, order in DEFAULT_ENVIRONMENTS:
        project.environments.append(Environment(name=env_name, protected=protected, promotion_order=order))
    s.add(project)
    s.flush()

    root.mkdir(parents=True, exist_ok=True)
    files = {
        "sdlc.yaml": yaml.safe_dump(manifest(project), sort_keys=False),
        "README.md": f"# {project.name}\n\n{project.description or 'TODO: describe the project.'}\n",
        ".gitignore": PROJECT_GITIGNORE,
        "docs/README.md": "# Documentation\n\nGenerated and maintained by SDLC Forge.\n",
        "CHANGELOG.md": "# Changelog\n\nAll notable changes are documented here "
        "(Keep a Changelog, SemVer).\n\n## [Unreleased]\n",
    }
    written = []
    for rel, content in files.items():
        res = workspace.write_text(workspace.project_path(slug, rel), content)
        written.append(res.path)

    git: dict[str, Any] = {"initialized": False}
    if init_git:
        if runner.which("git") is None:
            git["detail"] = "git not found on PATH; skipped"
        else:
            res = await runner.run(["git", "init", "-b", "main"], cwd=root, timeout=60)
            git = {"initialized": res.ok, "detail": (res.stdout or res.stderr).strip()[:300]}
    out = project_summary(project)
    out["files"] = written
    out["git"] = git
    out["path"] = str(root)
    return out


def list_projects(s: Session, include_archived: bool) -> list[dict[str, Any]]:
    stmt = select(Project).order_by(Project.created_at)
    if not include_archived:
        stmt = stmt.where(Project.archived.is_(False))
    return [
        {
            "slug": p.slug,
            "name": p.name,
            "phase": p.phase,
            "methodology": p.methodology,
            "archived": p.archived,
        }
        for p in s.scalars(stmt)
    ]


def _count_by(s: Session, model: Any, project: Project, column: Any) -> dict[str, int]:
    rows = s.execute(
        select(column, func.count()).where(model.project_id == project.id).group_by(column)
    ).all()
    return {str(k): int(v) for k, v in rows}


def status(s: Session, slug: str) -> dict[str, Any]:
    from sdlc_forge.services import gates  # local import: gates imports services

    project = get_project(s, slug, allow_archived=True)
    idx = PHASES.index(project.phase)
    next_phase = PHASES[idx + 1] if idx + 1 < len(PHASES) else None
    readiness = gates.evaluate(s, project, next_phase) if next_phase else None

    active = s.scalar(select(Sprint).where(Sprint.project_id == project.id, Sprint.status == "active"))
    sprint_info = None
    if active:
        stories = s.scalars(select(UserStory).where(UserStory.sprint_id == active.id)).all()
        committed = sum(st.story_points or 0 for st in stories)
        done = sum(st.story_points or 0 for st in stories if st.status == "done")
        sprint_info = {
            "name": active.name,
            "goal": active.goal,
            "end_date": active.end_date.isoformat(),
            "committed_points": committed,
            "done_points": done,
            "stories": len(stories),
        }
    high_risks = [
        {"key": r.key, "title": r.title, "score": r.probability * r.impact}
        for r in s.scalars(
            select(Risk).where(Risk.project_id == project.id, Risk.status.in_(["open", "mitigating"]))
        )
        if r.probability * r.impact >= 15
    ]
    last_gate = s.scalar(
        select(GateEvaluation)
        .where(GateEvaluation.project_id == project.id)
        .order_by(GateEvaluation.created_at.desc())
        .limit(1)
    )
    blocked_tasks = s.scalars(
        select(Task.key).where(Task.project_id == project.id, Task.status == "blocked")
    ).all()
    return {
        "project": {
            "slug": project.slug,
            "name": project.name,
            "phase": project.phase,
            "methodology": project.methodology,
            "archived": project.archived,
            "version": project.version,
        },
        "phase_progress": f"{idx + 1}/{len(PHASES)}",
        "next_phase": next_phase,
        "next_gate": None
        if readiness is None
        else {
            "ready": readiness["passed"],
            "failing": [r for r in readiness["results"] if not r["passed"]],
        },
        "counts": {
            "stakeholders": s.scalar(
                select(func.count()).select_from(Stakeholder).where(Stakeholder.project_id == project.id)
            ),
            "requirements_by_status": _count_by(s, Requirement, project, Requirement.status),
            "requirements_by_priority": _count_by(s, Requirement, project, Requirement.priority),
            "stories_by_status": _count_by(s, UserStory, project, UserStory.status),
            "tasks_by_status": _count_by(s, Task, project, Task.status),
        },
        "active_sprint": sprint_info,
        "high_risks": high_risks,
        "blocked_tasks": list(blocked_tasks),
        "last_gate_evaluation": None
        if last_gate is None
        else {
            "transition": f"{last_gate.from_phase} -> {last_gate.to_phase}",
            "passed": last_gate.passed,
            "advanced": last_gate.advanced,
            "at": last_gate.created_at.isoformat(),
            "override_reason": last_gate.override_reason,
        },
        "environments": [{"name": e.name, "protected": e.protected} for e in project.environments],
    }
