"""Toolsets: named groups of tools that can be switched on and off at runtime.

About 150 tools is too many for most MCP clients to choose from well, so tools
are registered into toolsets and only enabled toolsets are exposed. Changing
the set sends ``notifications/tools/list_changed``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from sdlc_forge.core.errors import ToolsetError

F = TypeVar("F", bound=Callable[..., Any])

# Every toolset from the plan. Ones without registered tools are reported as "planned".
CATALOG: dict[str, str] = {
    "core": "Server info, host prerequisite checks, toolsets, audit log, run logs",
    "project": "Projects and lifecycle phase gates",
    "requirements": "Stakeholders, requirements, validation, traceability",
    "planning": "Epics, stories, tasks, sprints, risks, roadmap",
    "architecture": "ADRs, components, C4 diagrams, API and data-model design",
    "ux": "Personas, screens, journeys, design system, wireframes and accessibility audit",
    "backend": "Backend scaffolding and code generation (FastAPI, Django or Express stack pack)",
    "frontend": "Frontend scaffolding and code generation (React + Vite or Next.js frontend pack)",
    "database": "Models, migrations (Alembic, Django or Knex), seed, backup/restore",
    "quality": "Lint, format, typecheck, complexity, pre-commit, code review",
    "testing": "Test plans, test runs, coverage, defects, UAT",
    "security": "Threat model, SAST, dependency audit, secret scan, SBOM, DAST",
    "vcs": "Git branches, commits, pushes, pull requests",
    "cicd": "CI/CD pipeline generation, validation and local runs",
    "containers": "Dockerfiles, compose, image builds, Kubernetes manifests",
    "environments": "Environments, config, secrets, env up/down/health",
    "deploy": "Deployments, promotion, rollback",
    "release": "Versioning, changelog, release candidates, publish, hotfix",
    "ops": "Observability, logs, metrics, SLOs, incidents, backups",
    "docs": "Documentation generation and docs site",
    "handover": "Client handover package, license report, training material",
    "governance": "Audit export, policies, compliance checklists",
    "tracker": "Sync stories and defects with an external issue tracker (GitHub Issues or Gitea)",
}

#: Named groups of toolsets for one stage of the work, so a client loads fewer tools. Use ``@name`` wherever a
#: toolset name is accepted (the ``toolsets`` setting, SDLC_TOOLSETS, toolsets_enable/disable). The core
#: toolset is always on; toolsets_enable adds more at any time.
PROFILES: dict[str, tuple[str, ...]] = {
    # inception and design: what to build, the plan, the architecture and the API/data design
    "plan": ("project", "requirements", "planning", "architecture", "ux", "docs", "governance", "tracker"),
    # construction: generate, test, review and commit the code, and its pipeline
    "build": (
        "project",
        "architecture",
        "ux",
        "backend",
        "frontend",
        "database",
        "quality",
        "testing",
        "security",
        "vcs",
        "cicd",
        "tracker",
    ),
    # delivery and maintenance: images, environments, deploys, releases, operations and handover
    "operate": (
        "project",
        "containers",
        "environments",
        "deploy",
        "release",
        "ops",
        "security",
        "vcs",
        "cicd",
        "docs",
        "handover",
        "governance",
    ),
    "all": tuple(n for n in CATALOG if n != "core"),  # core is always on
}


def expand(names: list[str]) -> list[str]:
    """Toolset names with ``@profile`` entries replaced by their toolsets (order kept, no duplicates)."""
    out: list[str] = []
    for name in names:
        if name.startswith("@"):
            members = PROFILES.get(name[1:])
            if members is None:
                known = ", ".join("@" + p for p in PROFILES)
                raise ToolsetError(f"unknown profile {name}; profiles: {known}")
            out.extend(members)
        else:
            out.append(name)
    return list(dict.fromkeys(out))


@dataclass
class ToolSpec:
    name: str
    fn: Callable[..., Any]
    title: str | None = None
    description: str | None = None
    annotations: ToolAnnotations | None = None


@dataclass
class Toolset:
    name: str
    description: str
    tools: list[ToolSpec] = field(default_factory=list)


class ToolsetManager:
    def __init__(self, server: MCPServer) -> None:
        self.server = server
        self.toolsets: dict[str, Toolset] = {n: Toolset(n, d) for n, d in CATALOG.items()}
        # Toolsets switched on as a whole: by the ``toolsets`` setting, or by the agent (toolsets_enable).
        self.enabled: set[str] = set()
        # Single tools shown on top of those, chosen for the active project's phase (toolsets_follow_phase).
        self.phase_tools: set[str] = set()
        # The tools the MCP server currently lists.
        self.shown: set[str] = set()

    def tool(
        self,
        toolset: str,
        *,
        name: str | None = None,
        title: str | None = None,
        description: str | None = None,
        read_only: bool = False,
        destructive: bool = False,
        idempotent: bool = False,
        open_world: bool = False,
    ) -> Callable[[F], F]:
        if toolset not in self.toolsets:
            raise ToolsetError(f"unknown toolset {toolset!r}")

        def decorator(fn: F) -> F:
            spec = ToolSpec(
                name=name or fn.__name__,
                fn=fn,
                title=title,
                description=description,
                annotations=ToolAnnotations(
                    title=title,
                    read_only_hint=read_only,
                    destructive_hint=destructive,
                    idempotent_hint=idempotent,
                    open_world_hint=open_world,
                ),
            )
            self.toolsets[toolset].tools.append(spec)
            if toolset in self.enabled or spec.name in self.phase_tools:
                self._add(spec)
            return fn

        return decorator

    def _add(self, spec: ToolSpec) -> None:
        if spec.name in self.shown:
            return
        self.server.add_tool(
            spec.fn,
            name=spec.name,
            title=spec.title,
            description=spec.description,
            annotations=spec.annotations,
        )
        self.shown.add(spec.name)

    def _sync(self) -> bool:
        """Show exactly the tools of the enabled toolsets plus the phase tools; True when the list changed."""
        wanted = {spec.name for n in self.enabled for spec in self.toolsets[n].tools} | self.phase_tools
        changed = False
        for ts in self.toolsets.values():
            for spec in ts.tools:
                if spec.name in wanted and spec.name not in self.shown:
                    self._add(spec)
                    changed = True
                elif spec.name not in wanted and spec.name in self.shown:
                    self.server.remove_tool(spec.name)
                    self.shown.discard(spec.name)
                    changed = True
        return changed

    def set_phase_tools(self, names: set[str]) -> bool:
        """Show these tools besides the enabled toolsets, replacing the previous set; True on a change."""
        self.phase_tools = set(names)
        return self._sync()

    def find(self, name: str) -> tuple[str, ToolSpec] | None:
        """The listed tool called ``name`` and its toolset."""
        return self.locate(name) if name in self.shown else None

    def locate(self, name: str) -> tuple[str, ToolSpec] | None:
        """The registered tool called ``name`` and its toolset, listed or not."""
        for ts in self.toolsets.values():
            for spec in ts.tools:
                if spec.name == name:
                    return ts.name, spec
        return None

    def _validate(self, names: list[str]) -> list[str]:
        names = expand(names)
        unknown = [n for n in names if n not in self.toolsets]
        if unknown:
            raise ToolsetError(f"unknown toolset(s): {', '.join(unknown)}; known: {', '.join(self.toolsets)}")
        return names

    def enable(self, names: list[str]) -> list[str]:
        """Enable toolsets; returns the names that were newly enabled."""
        changed = []
        for n in self._validate(names):
            if n in self.enabled:
                continue
            self.enabled.add(n)
            changed.append(n)
        self._sync()
        return changed

    def disable(self, names: list[str]) -> list[str]:
        changed = []
        for n in self._validate(names):
            if n == "core":
                raise ToolsetError("the core toolset cannot be disabled")
            if n not in self.enabled:
                continue
            self.enabled.discard(n)
            changed.append(n)
        self._sync()
        return changed

    def describe(self) -> list[dict[str, Any]]:
        return [
            {
                "name": ts.name,
                "description": ts.description,
                "enabled": ts.name in self.enabled,
                "listed_tools": sum(spec.name in self.shown for spec in ts.tools),
                "status": "available" if ts.tools else "planned",
                "profiles": ["@" + p for p, members in PROFILES.items() if ts.name in members],
                "tools": [t.name for t in ts.tools],
            }
            for ts in self.toolsets.values()
        ]

    def profiles(self) -> dict[str, dict[str, Any]]:
        """Each profile's toolsets and how many tools it exposes (core included)."""
        out = {}
        for name, members in PROFILES.items():
            sets = list(dict.fromkeys(("core", *members)))
            out["@" + name] = {
                "toolsets": sets,
                "tools": sum(len(self.toolsets[n].tools) for n in sets if n in self.toolsets),
            }
        return out
