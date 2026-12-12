"""Stack packs: the generated frameworks SDLC Forge can build a project with.

A stack preset (services.projects.STACK_PRESETS) names a backend framework and a frontend framework; the
frameworks are stored in project.stack and select the packs here. See base.BackendPack and
frontend_base.FrontendPack for the interfaces and docs/stack-packs.md for how to add a pack.
"""

from __future__ import annotations

from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Project
from sdlc_forge.services.packs.base import (
    ADDONS,
    STORAGE_BACKENDS,
    BackendPack,
    CiProfile,
    Command,
    Design,
    GovernanceMarker,
    ToolRun,
    feature_flags,
)
from sdlc_forge.services.packs.django import DjangoPack
from sdlc_forge.services.packs.express import ExpressPack
from sdlc_forge.services.packs.fastapi import FastApiPack
from sdlc_forge.services.packs.frontend_base import FrontendDesign, FrontendPack
from sdlc_forge.services.packs.nextjs import NextJsPack
from sdlc_forge.services.packs.react_vite import ReactVitePack

__all__ = [
    "ADDONS",
    "BACKEND_PACKS",
    "DEFAULT_BACKEND",
    "DEFAULT_FRONTEND",
    "FRONTEND_PACKS",
    "STORAGE_BACKENDS",
    "BackendPack",
    "CiProfile",
    "Command",
    "Design",
    "FrontendDesign",
    "FrontendPack",
    "GovernanceMarker",
    "ToolRun",
    "backend_pack",
    "feature_flags",
    "frontend_pack",
    "frontend_pack_for_framework",
    "pack_for_framework",
]

BACKEND_PACKS: dict[str, BackendPack] = {p.framework: p for p in (FastApiPack(), DjangoPack(), ExpressPack())}
DEFAULT_BACKEND = "fastapi"


def pack_for_framework(framework: str | None) -> BackendPack:
    key = framework or DEFAULT_BACKEND
    if key not in BACKEND_PACKS:
        raise SDLCError(f"no backend pack for framework {key!r}; available: {', '.join(BACKEND_PACKS)}")
    return BACKEND_PACKS[key]


def backend_pack(project: Project) -> BackendPack:
    """The backend pack a project was created with (projects created before packs existed use FastAPI)."""
    stack: dict[str, Any] = project.stack or {}
    return pack_for_framework((stack.get("backend") or {}).get("framework"))


FRONTEND_PACKS: dict[str, FrontendPack] = {p.framework: p for p in (ReactVitePack(), NextJsPack())}
DEFAULT_FRONTEND = "react"


def frontend_pack_for_framework(framework: str | None) -> FrontendPack:
    key = framework or DEFAULT_FRONTEND
    for p in FRONTEND_PACKS.values():
        if key in (p.framework, p.scaffold_name):
            return p
    raise SDLCError(f"no frontend pack for framework {key!r}; available: {', '.join(FRONTEND_PACKS)}")


def frontend_pack(project: Project) -> FrontendPack:
    """The frontend pack a project was created with (API-only presets and older projects use React)."""
    stack: dict[str, Any] = project.stack or {}
    return frontend_pack_for_framework((stack.get("frontend") or {}).get("framework"))
