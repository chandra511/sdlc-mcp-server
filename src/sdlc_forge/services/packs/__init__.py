"""Stack packs: the generated frameworks SDLC Forge can build a project with.

A stack preset (services.projects.STACK_PRESETS) names a backend framework and a frontend framework; the
framework is stored in project.stack and selects the pack here. See base.BackendPack for the interface and
docs/stack-packs.md for how to add a pack.
"""

from __future__ import annotations

from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Project
from sdlc_forge.services.packs.base import BackendPack, CiProfile, Command, Design, GovernanceMarker, ToolRun
from sdlc_forge.services.packs.django import DjangoPack
from sdlc_forge.services.packs.express import ExpressPack
from sdlc_forge.services.packs.fastapi import FastApiPack

__all__ = [
    "BACKEND_PACKS",
    "DEFAULT_BACKEND",
    "BackendPack",
    "CiProfile",
    "Command",
    "Design",
    "GovernanceMarker",
    "ToolRun",
    "backend_pack",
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
