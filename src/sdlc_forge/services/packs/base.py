"""The stack-pack interface: everything SDLC Forge needs to know about a generated backend framework.

A *backend pack* turns the project design (data model, API design, auth and roles) into a working service
under ``backend/`` and tells the rest of SDLC Forge how to operate it: which commands migrate, serve and
export the live OpenAPI document, where migrations live and how to review them, what runs inside the
container image, and which files prove the security controls the compliance checklists look for.

Everything else (design validation, the file writer with region-marked regeneration and the hash manifest,
virtualenv install, pytest runs, compose/Kubernetes/CI generation, quality and security scanners, gates)
is shared and calls into the pack through this interface. ``docs/stack-packs.md`` is the guide for
writing a new pack.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from sdlc_forge.core.codegen import GenFile
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project
from sdlc_forge.services import codegen_python as cg


@dataclass(frozen=True)
class Command:
    """A command run with the backend's virtualenv Python: ``python <args>`` in backend/, with extra
    environment variables."""

    args: list[str]
    env: dict[str, str] = field(default_factory=dict)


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
    #: the CI shell step that applies migrations to $TEST_DATABASE_URL (run in backend/ with the venv active)
    ci_migrate: ClassVar[str]
    #: SQL (psql -tAc) printing the schema version of a restored database (disaster-recovery drill)
    schema_version_sql: ClassVar[str]
    #: Python run in the venv (argv[1] = output path) that writes the live OpenAPI document as JSON
    openapi_export_script: ClassVar[str]
    #: Python run in the venv for db_query: argv[1] = database url, argv[2] = SQL, argv[3] = row limit;
    #: prints {"columns", "rows", "truncated"} as JSON on its last line and never writes
    query_script: ClassVar[str]
    #: import lines and fixture signature for acceptance-test stubs (testing_acceptance_stubs)
    acceptance_imports: ClassVar[list[str]]
    acceptance_fixtures: ClassVar[str]
    #: control -> file and marker: authentication, lockout, refresh, passwords, headers, validation,
    #: errors, logging (see services.governance)
    governance: ClassVar[dict[str, GovernanceMarker]]

    # ---- code generation ----------------------------------------------------------------------------

    @abstractmethod
    def context(self, project: Project, entities: list[DataEntity], *, default_db_url: str) -> dict[str, Any]:
        """Template context for the static files (project name, auth on/off, user id type...)."""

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
        """Arguments after the venv python that start the dev server on 127.0.0.1:<port>."""

    @abstractmethod
    def e2e_commands(self) -> dict[str, list[str]]:
        """For the frontend's Playwright harness: {"migrate": [...], "serve": [... "{port}" ...]} run with
        the backend's venv python ("{port}" is replaced by the port)."""

    # ---- migrations ------------------------------------------------------------------------------------

    def migrations_dir(self, backend: Path) -> Path:
        return backend / self.migrations_rel

    def migration_files(self, backend: Path) -> list[Path]:
        d = self.migrations_dir(backend)
        return sorted(p for p in d.glob("*.py") if p.name != "__init__.py") if d.is_dir() else []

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
        }
