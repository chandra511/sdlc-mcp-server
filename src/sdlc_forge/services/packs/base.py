"""The stack-pack interface: everything SDLC Forge needs to know about a generated backend framework.

A *backend pack* turns the project design (data model, API design, auth and roles) into a working service
under ``backend/`` and tells the rest of SDLC Forge how to operate it: which commands migrate, serve and
export the live OpenAPI document, where migrations live and how to review them, what runs inside the
container image, and which files prove the security controls the compliance checklists look for.

A pack also brings its *toolchain*: how dependencies are installed, which program runs the code (a
project virtualenv's Python, or Node), how tests, linters, type checkers and scanners are invoked and which
output format each one produces. ``packs.python.PythonBackendPack`` and ``packs.node.NodeBackendPack``
implement those hooks once per language.

Everything else (design validation, the file writer with region-marked regeneration and the hash manifest,
the runner policy, result parsing, compose/Kubernetes/CI generation, findings, gates) is shared and calls
into the pack through this interface; it never branches on the framework. ``docs/stack-packs.md`` is the
guide for writing a new pack.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from sdlc_forge.core.codegen import GenFile
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project
from sdlc_forge.services import codegen_python as cg

#: backend add-ons, in the order their files are generated (backend_add_background_jobs, backend_add_cache,
#: backend_add_email, backend_add_file_storage); stored in project.stack["backend"]["features"]
ADDONS = ("jobs", "cache", "email", "storage")
STORAGE_BACKENDS = ("local", "s3")


def feature_flags(state: dict[str, Any]) -> dict[str, Any]:
    """The template view of the enabled add-ons: every key is always present (StrictUndefined templates).
    jobs/cache/email are booleans, storage is "local", "s3" or None, redis is true when jobs or cache need
    a Redis server."""
    raw = dict(state.get("features") or {})
    storage = raw.get("storage") or None
    flags: dict[str, Any] = {k: bool(raw.get(k)) for k in ("jobs", "cache", "email")}
    flags["storage"] = (storage or {}).get("backend", "local") if isinstance(storage, dict) else storage
    flags["redis"] = flags["jobs"] or flags["cache"]
    flags["any"] = any(flags[k] for k in ADDONS)
    return flags


@dataclass(frozen=True)
class Command:
    """A command run in backend/ with extra environment variables: the pack's runtime
    (``BackendPack.runtime``: the virtualenv Python, or node) followed by ``args``; or, when ``program`` is
    set, that allowlisted executable (e.g. ``npm``) followed by ``args``."""

    args: list[str]
    env: dict[str, str] = field(default_factory=dict)
    program: str | None = None


@dataclass(frozen=True)
class ToolRun:
    """A quality or security tool run on the backend: the command, the name recorded on the scan, and the
    output format SDLC Forge parses (one of PARSERS in services.toolparse)."""

    tool: str
    format: str
    command: Command
    timeout: float = 900


@dataclass(frozen=True)
class CiProfile:
    """Shell steps (run in backend/) for the generated CI pipelines (GitHub Actions and GitLab CI)."""

    #: GitHub Actions steps that set up the language runtime (e.g. actions/setup-python)
    gh_setup: list[dict[str, Any]]
    #: container image for GitLab CI jobs
    gitlab_image: str
    #: installs the backend with its dev tools
    install: str
    lint: list[str]
    typecheck: list[str]
    #: runs the tests with coverage (fails under 80%) and writes junit.xml
    test: str
    #: dependency audit and SAST
    security: list[str]
    #: files under backend/ kept as test artifacts
    artifacts: list[str]
    #: installs the backend for the Playwright job (run in backend/)
    e2e_install: str


@dataclass
class Design:
    """The validated design a pack generates code from (built by services.backend.generate)."""

    project: Project
    entities: list[DataEntity]
    endpoints: list[ApiEndpoint]
    classified: cg.Classified
    auth: bool
    role_default: str | None

    @property
    def by_name(self) -> dict[str, DataEntity]:
        return {e.name: e for e in self.entities}


@dataclass(frozen=True)
class GovernanceMarker:
    """A file (relative to the project root) and a string in it that shows a control is implemented."""

    path: str
    needle: str


class BackendPack(ABC):
    """One generated backend framework. Subclass it, then register an instance in ``packs.BACKEND_PACKS``."""

    #: key stored in project.stack["backend"]["framework"] and used by stack presets
    framework: ClassVar[str]
    #: human-readable name, e.g. "Django 5.2 + Django REST framework"
    title: ClassVar[str]
    #: template folder under src/sdlc_forge/templates/
    template_dir: ClassVar[str]
    #: the folder that holds migration scripts, relative to backend/
    migrations_rel: ClassVar[str]
    #: the command the container image runs to migrate (compose `migrate` service, Kubernetes Job, Helm hook)
    container_migrate: ClassVar[list[str]]
    #: the command the image runs as the background-job worker (backend_add_background_jobs)
    worker_command: ClassVar[list[str]]
    #: the CI shell step that applies migrations to $TEST_DATABASE_URL (run in backend/ with the venv active)
    ci_migrate: ClassVar[str]
    #: SQL (psql -tAc) printing the schema version of a restored database (disaster-recovery drill)
    schema_version_sql: ClassVar[str]
    #: script run with script_args (first argument = output path) that writes the live OpenAPI document as
    #: JSON; it is saved under .sdlc/scripts/ with script_suffix
    openapi_export_script: ClassVar[str]
    #: script for db_query, run with script_args: database url, SQL, row limit; prints
    #: {"columns", "rows", "truncated"} as JSON on its last line and never writes
    query_script: ClassVar[str]
    #: control -> file and marker: authentication, lockout, refresh, passwords, headers, validation,
    #: errors, logging (see services.governance)
    governance: ClassVar[dict[str, GovernanceMarker]]
    #: file name pattern of migration scripts in migrations_rel
    migration_glob: ClassVar[str] = "*.py"
    #: the module behind GET /metrics, relative to backend/ (observability_setup checks it was generated); it
    #: must export http_requests_total, http_request_duration_seconds (buckets: services.ops.BUCKETS) and
    #: http_requests_in_progress with the labels the alert rules and the dashboard use
    metrics_rel: ClassVar[str] = "app/core/metrics.py"
    #: (glob under backend/, regex with groups router, method, path) for the static route scan of api_drift;
    #: route registrations must look like ``router.get("/path"`` so drift is found without importing the app
    route_scan: ClassVar[tuple[str, str]]

    # ---- toolchain --------------------------------------------------------------------------------------
    #: package ecosystem of the backend's dependencies ("pypi" or "npm"): SBOM purls, licence and update
    #: reports
    ecosystem: ClassVar[str]
    #: file suffix for scripts SDLC Forge writes and runs with script_args (".py", ".mjs")
    script_suffix: ClassVar[str]
    #: load generator for testing_load (run with script_args: url, users, seconds; prints JSON metrics)
    load_test_script: ClassVar[str]
    ci: ClassVar[CiProfile]

    @abstractmethod
    def runtime(self, backend: Path) -> str | None:
        """The program that runs the backend's code (argv[0] of every Command without ``program``): the
        project virtualenv's python, or ``node``. None until backend_install has installed the
        dependencies."""

    @abstractmethod
    async def install(self, runner: Runner, backend: Path, *, upgrade: bool) -> dict[str, Any]:
        """Install the backend with its dev tools: {"ok", "steps": [...], ...}."""

    def script_args(self, script: str, *args: str) -> list[str]:
        """Arguments after the runtime that run one of SDLC Forge's helper scripts."""
        return [script, *args]

    @abstractmethod
    def test_command(
        self, *, junit: Path, coverage_dir: Path | None, keyword: str | None, path: str | None
    ) -> Command:
        """Run the generated suite, writing JUnit XML to ``junit`` (and coverage to ``coverage_dir``)."""

    @abstractmethod
    def coverage_percent(self, output: str, coverage_dir: Path) -> int | None:
        """Total line coverage after test_command ran with coverage."""

    @abstractmethod
    def seed_command(self, count: int) -> Command:
        """Insert development seed data."""

    @abstractmethod
    def lint_tool(self, *, fix: bool) -> ToolRun: ...

    @abstractmethod
    def complexity_tool(self, limit: int) -> ToolRun:
        """Functions with cyclomatic complexity above ``limit`` (same format as lint_tool)."""

    @abstractmethod
    def format_commands(self, *, check: bool) -> list[Command]:
        """Format the code (``check``: only report); the first command's output is read by format_summary."""

    @abstractmethod
    def format_summary(self, output: str, *, check: bool) -> tuple[int, list[str]]:
        """(files reformatted or to reformat, files that would be reformatted when ``check``)."""

    @abstractmethod
    def typecheck_tool(self) -> ToolRun: ...

    @abstractmethod
    def sast_tool(self) -> ToolRun: ...

    @abstractmethod
    def audit_tool(self) -> ToolRun:
        """Known vulnerabilities in the installed dependencies."""

    @abstractmethod
    async def installed_packages(self, runner: Runner, backend: Path) -> list[dict[str, Any]] | None:
        """Installed third-party packages: [{"name", "version", "dev": bool, "license": str | None}]
        (None when they cannot be listed)."""

    @abstractmethod
    def outdated_command(self) -> Command:
        """Lists outdated dependencies; parsed by services.toolparse.parse_outdated(ecosystem, output)."""

    @abstractmethod
    def acceptance_stub(
        self, key: str, title: str, story: str, criteria: list[str]
    ) -> tuple[str, str, dict[str, str]]:
        """(path under backend/, content, extra files {path: content} created if missing) for the skipped
        acceptance tests of one story."""

    # ---- code generation ----------------------------------------------------------------------------

    @abstractmethod
    def context(self, project: Project, entities: list[DataEntity], *, default_db_url: str) -> dict[str, Any]:
        """Template context for the static files (project name, auth on/off, user id type...)."""

    def addon_files(self, ctx: dict[str, Any]) -> list[GenFile]:
        """Files of the enabled add-ons (ctx["features"]): every template under
        ``<template_dir>/addons/<feature>/`` rendered to the same path under backend/ without ``.j2``.
        A ``.once`` before the suffix (``tasks.once.py.j2``) makes the file the developer's after the first
        write; everything else is regenerated."""
        from sdlc_forge.services.packs.frontend_base import template_files

        features = ctx.get("features") or {}
        files: list[GenFile] = []
        for feature in ADDONS:
            if not features.get(feature):
                continue
            for rel, _ in template_files(f"{self.template_dir}/addons/{feature}"):
                out = rel.removesuffix(".j2")
                mode = "once" if ".once." in out else "owned"
                out = out.replace(".once.", ".")
                text = render(f"{self.template_dir}/addons/{feature}/{rel}", **ctx)
                files.append(GenFile(f"backend/{out}", text, mode))  # type: ignore[arg-type]
        return files

    @abstractmethod
    def static_files(self, ctx: dict[str, Any]) -> list[GenFile]:
        """Framework files that do not depend on entities: settings, app entry point, health and metrics,
        error handling, logging, auth (when ctx["auth"]), Dockerfile, pyproject, test fixtures."""

    @abstractmethod
    def design_files(self, design: Design) -> list[GenFile]:
        """Files generated from the design: models, schemas/serializers, services (mode "once"), routes
        with the designed paths and operation ids, factories, CRUD tests and the seed script."""

    @abstractmethod
    def write_custom(
        self,
        workspace: Workspace,
        project: Project,
        custom: list[ApiEndpoint],
        entities: list[DataEntity],
        *,
        dry_run: bool,
    ) -> dict[str, Any]:
        """Create or extend the hand-edited module with 501 stubs for non-CRUD endpoints. Existing stub
        bodies are never touched; only new stubs are appended. Returns {"stubs_added": [...]}."""

    def ownership_rules(self, design: Design) -> dict[str, tuple[str, list[str]]]:
        """Entity name -> (owner column, roles that bypass the rule) for packs that generate per-record
        ownership checks; reported by backend_generate. Default: none."""
        return {}

    def generate_note(self) -> str:
        return (
            "Custom endpoints are 501 stubs in backend/app/api/v1/custom.py until implemented. "
            "Business rules go in backend/app/services/<entity>.py (never overwritten)."
        )

    # ---- running ---------------------------------------------------------------------------------------

    @abstractmethod
    def run_args(self, port: int) -> list[str]:
        """Arguments after the runtime that start the dev server on 127.0.0.1:<port>."""

    @abstractmethod
    def e2e_commands(self) -> dict[str, list[str]]:
        """For the frontend's Playwright harness: {"migrate": [...], "seed": [...],
        "serve": [... "{port}" ...]} run with the runtime ("{port}" is replaced by the port)."""

    @abstractmethod
    def e2e_runtime_js(self) -> str:
        """A JavaScript expression for the runtime in the Playwright starter (``backend`` is the backend
        folder, ``join`` is node:path's)."""

    # ---- migrations ------------------------------------------------------------------------------------

    def migrations_dir(self, backend: Path) -> Path:
        return backend / self.migrations_rel

    def migration_files(self, backend: Path) -> list[Path]:
        d = self.migrations_dir(backend)
        return sorted(p for p in d.glob(self.migration_glob) if p.name != "__init__.py") if d.is_dir() else []

    @abstractmethod
    def revision_of(self, path: Path) -> str | None:
        """The revision id of a migration file (what db_migrate targets and acknowledgements record)."""

    @abstractmethod
    def review_file(self, path: Path) -> dict[str, Any]:
        """Static safety review (see services.migration_review): file, revision, safe, destructive, counts,
        operations, findings."""

    @abstractmethod
    def mig_create(self, url: str, message: str, autogenerate: bool) -> Command: ...

    def mig_prepare_autogenerate(self, url: str) -> Command | None:
        """A command to run before autogenerating (e.g. bring the dev database to head), or None."""
        return None

    @abstractmethod
    def mig_upgrade(self, url: str, target: str) -> Command: ...

    @abstractmethod
    def mig_downgrade(self, url: str, target: str, backend: Path, current: str | None) -> Command: ...

    @abstractmethod
    def mig_status(self, url: str) -> list[Command]:
        """Commands whose outputs parse_status turns into the current revision and the heads."""

    @abstractmethod
    def parse_status(self, outputs: list[str]) -> tuple[str | None, list[str]]: ...

    @abstractmethod
    def pending(self, backend: Path, current: str | None) -> list[Path]:
        """Migration files not applied yet when the database is at ``current``."""

    def no_changes(self, output: str) -> bool:
        """True when a create command reported that the models have no changes (nothing was written)."""
        return False

    # ---- description ---------------------------------------------------------------------------------

    def describe(self) -> dict[str, Any]:
        return {
            "framework": self.framework,
            "title": self.title,
            "templates": self.template_dir,
            "migrations": f"backend/{self.migrations_rel}",
            "container_migrate": self.container_migrate,
            "ecosystem": self.ecosystem,
        }
