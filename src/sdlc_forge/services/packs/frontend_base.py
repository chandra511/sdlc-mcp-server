"""The frontend-pack interface: everything SDLC Forge needs to know about a generated frontend framework.

A *frontend pack* turns the project design (the OpenAPI contract, the data model, auth and roles) into a web
app under ``frontend/`` and tells the rest of SDLC Forge how to operate it: which files it writes, how its
dev server starts, where the production build lands, what its container listens on and needs at runtime,
which CI steps check it and how a custom page is added.

Everything else (the file writer and hash manifest, npm install/build/lint/test, Playwright, quality and
security scanners, compose/Kubernetes/Helm/CI generation, gates) is shared and calls into the pack through
this interface. ``docs/stack-packs.md`` is the guide for writing a new pack.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from importlib import resources as pkg_resources
from typing import Any, ClassVar

from sdlc_forge.core.codegen import GenFile
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, DataEntity, Project
from sdlc_forge.services import codegen_ts as ts
from sdlc_forge.services import ux

FRONTEND = "frontend"
#: the template folder every pack starts from (framework-neutral React code, e2e test, backend starter)
COMMON_TEMPLATES = "frontend-common"
#: template files whose names cannot be shipped as-is in a Python package
RENAMES = {"gitignore": ".gitignore", "env.example": ".env.example", "dockerignore": ".dockerignore"}
#: ports used by the generated apps (the backend's dev port, and the pair Playwright starts)
PORTS = {"backend": 8000, "e2e_backend": 8011, "e2e_frontend": 5183}

PAGE_NAME = re.compile(r"^[A-Z][A-Za-z0-9]{1,40}$")
PAGE_ROUTE = re.compile(r"^/[a-z0-9/-]*$")


@dataclass
class FrontendDesign:
    """The design a frontend pack generates code from (built by services.frontend)."""

    project: Project
    spec: dict[str, Any]
    entities: list[DataEntity]
    endpoints: list[ApiEndpoint]
    auth: bool
    default_role: str | None
    #: src/screens.meta.json (services.ux.screens_meta) and src/theme.css (services.ux.theme_css)
    screens: dict[str, Any] = field(default_factory=lambda: {"screens": [], "home": {}})
    theme_css: str = ""

    @property
    def user(self) -> DataEntity | None:
        return next((e for e in self.entities if e.name == "User"), None)


def js_args(args: list[str]) -> str:
    """A JS array literal of process arguments; "{port}" placeholders refer to the script's `port`."""
    out = []
    for arg in args:
        if arg == "{port}":
            out.append("port")
        elif "{port}" in arg:
            out.append("`" + arg.replace("{port}", "${port}") + "`")
        else:
            out.append(json.dumps(arg))
    return "[" + ", ".join(out) + "]"


def template_files(template_dir: str) -> list[tuple[str, str]]:
    """(relative path inside the template folder, text) for every file in it."""
    root = pkg_resources.files("sdlc_forge").joinpath("templates", template_dir)
    out: list[tuple[str, str]] = []

    def walk(node: Any, prefix: str) -> None:
        for child in sorted(node.iterdir(), key=lambda c: c.name):
            rel = f"{prefix}{child.name}"
            if child.is_dir():
                walk(child, rel + "/")
            else:
                out.append((rel, child.read_text(encoding="utf-8")))

    walk(root, "")
    return out


def validate_page(name: str, route: str) -> None:
    if not PAGE_NAME.match(name):
        raise SDLCError("name must be PascalCase, e.g. 'Reports'")
    if not PAGE_ROUTE.match(route):
        raise SDLCError("route must look like /reports or /reports/monthly")


class FrontendPack(ABC):
    """One generated frontend framework. Subclass it, then register an instance in
    ``packs.FRONTEND_PACKS``."""

    #: key used by stack presets in project.stack["frontend"]["framework"]
    framework: ClassVar[str]
    #: the name frontend_scaffold records in project.stack["frontend"]["framework"] (looked up too)
    scaffold_name: ClassVar[str]
    #: human-readable name, e.g. "Next.js (App Router) + TypeScript"
    title: ClassVar[str]
    #: template folders under src/sdlc_forge/templates/, applied in order (a later file replaces an
    #: earlier one with the same path); ``COMMON_TEMPLATES`` holds the framework-neutral React code
    template_dirs: ClassVar[tuple[str, ...]]
    #: files (relative to frontend/) written once and then owned by the user
    once: ClassVar[frozenset[str]] = frozenset()
    #: the dev server's default port
    dev_port: ClassVar[int]
    #: the production build folder, relative to frontend/ (frontend_build reports its size)
    build_dir: ClassVar[str]
    #: the port the production container listens on (compose, Kubernetes, Helm, DAST target)
    container_port: ClassVar[int] = 8080
    #: the uid the production container runs as (Kubernetes securityContext)
    container_uid: ClassVar[int]
    #: writable paths the container needs on a read-only root filesystem (tmpfs / emptyDir)
    container_writable: ClassVar[tuple[str, ...]] = ("/tmp",)  # noqa: S108 - paths inside the container
    #: readiness and liveness probe paths of the production container
    probe_paths: ClassVar[tuple[str, str]] = ("/", "/")
    #: Kubernetes resources for the production container (Helm values)
    container_resources: ClassVar[dict[str, Any]]
    #: Playwright locator for error alerts the e2e test expects none of (a framework may render its own
    #: empty live regions, e.g. the Next.js route announcer)
    e2e_alerts: ClassVar[str] = 'page.getByRole("alert")'
    #: CI steps run in frontend/ after `npm ci`: (name, shell command)
    ci_steps: ClassVar[tuple[tuple[str, str], ...]] = (
        ("Lint", "npm run lint"),
        ("Type-check", "npm run typecheck"),
        ("Unit tests", "npm test"),
        ("Build", "npm run build"),
    )

    # ---- runtime ----------------------------------------------------------------------------------

    def container_env(self, backend_url: str) -> dict[str, str]:
        """Environment variables the production container needs; ``backend_url`` is where the API lives
        inside the deployment (e.g. http://backend:8000). Default: none."""
        return {}

    @abstractmethod
    def dev_command(self, port: int) -> list[str]:
        """The command (run in frontend/) that starts the dev server on 127.0.0.1:port. The dev server
        reads BACKEND_URL for the API it proxies to."""

    # ---- generation -------------------------------------------------------------------------------

    def context(self, project: Project, e2e: dict[str, list[str]], e2e_runtime_js: str) -> dict[str, Any]:
        """Template context for static files; ``e2e`` and ``e2e_runtime_js`` come from the backend pack
        (``e2e_commands()`` and ``e2e_runtime_js()``)."""
        return {
            "e2e_migrate": js_args(e2e["migrate"]),
            "e2e_seed": js_args(e2e["seed"]),
            "e2e_serve": js_args(e2e["serve"]),
            "e2e_runtime": e2e_runtime_js,
            "name": project.name,
            "slug": project.slug,
            "version": project.version,
            "backend_port": PORTS["backend"],
            "frontend_port": self.dev_port,
            "e2e_backend_port": PORTS["e2e_backend"],
            "e2e_frontend_port": PORTS["e2e_frontend"],
            "e2e_alerts": self.e2e_alerts,
            # frontend_add_form: react-hook-form, @hookform/resolvers and zod in package.json
            "forms": bool(((getattr(project, "stack", None) or {}).get("frontend") or {}).get("forms")),
        }

    def static_files(self, ctx: dict[str, Any]) -> list[GenFile]:
        """GenFiles that do not depend on the design: every template folder, rendered (.j2) and renamed."""
        files: dict[str, GenFile] = {}
        for template_dir in self.template_dirs:
            for rel, text in template_files(template_dir):
                out = rel
                if rel.endswith(".j2"):
                    out = rel[:-3]
                    text = render(f"{template_dir}/{rel}", **ctx)
                parts = out.split("/")
                parts[-1] = RENAMES.get(parts[-1], parts[-1])
                out = "/".join(parts)
                files[out] = GenFile(f"{FRONTEND}/{out}", text, "once" if out in self.once else "owned")
        return [files[k] for k in sorted(files)]

    def design_files(self, design: FrontendDesign) -> tuple[list[GenFile], dict[str, Any]]:
        """GenFiles generated from the design, and a summary for tool output.

        The default writes the typed API client (``src/api/types.ts``, ``endpoints.ts``, ``auth.ts``) from
        the OpenAPI document and the entity metadata (``src/entities.meta.json``, ``src/entities.ts``) and
        app settings (``src/app.config.json``) the generic pages are driven by."""
        user = design.user
        types = ts.build_types(design.spec)
        endpoints_ts, names = ts.build_endpoints(design.spec)
        meta = ts.build_meta(design.entities, design.endpoints, design.auth, design.default_role)
        config = ts.build_app_config(design.project.name, design.auth, design.default_role, user)
        files = [
            GenFile(f"{FRONTEND}/src/api/types.ts", types),
            GenFile(f"{FRONTEND}/src/api/endpoints.ts", endpoints_ts),
            GenFile(f"{FRONTEND}/src/api/auth.ts", ts.build_auth_ts(design.auth, names)),
            GenFile(f"{FRONTEND}/src/entities.meta.json", json.dumps(meta, indent=2) + "\n"),
            GenFile(f"{FRONTEND}/src/entities.ts", ts.build_entities_ts(meta)),
            GenFile(f"{FRONTEND}/src/app.config.json", json.dumps(config, indent=2) + "\n"),
            GenFile(f"{FRONTEND}/src/screens.meta.json", json.dumps(design.screens, indent=2) + "\n"),
            GenFile(f"{FRONTEND}/src/theme.css", design.theme_css or ux.theme_css(None)),
        ]
        summary = {
            "operations": len(names),
            "entities": [
                {"name": e["name"], "route": e["route"], "ops": sorted(e["ops"])} for e in meta["entities"]
            ],
            "auth": design.auth,
            "default_role": design.default_role,
        }
        return files, summary

    @abstractmethod
    def add_page(
        self,
        workspace: Workspace,
        project: Project,
        *,
        name: str,
        route: str,
        title: str,
        auth_required: bool,
    ) -> dict[str, Any]:
        """Create a user-owned page component and register it at ``route`` (frontend_add_page). Returns
        ``{"page": <path>, "route": route, "registered_in": <path>}``."""

    def describe(self) -> dict[str, Any]:
        return {
            "framework": self.framework,
            "title": self.title,
            "dev_port": self.dev_port,
            "build_dir": self.build_dir,
            "container_port": self.container_port,
        }
