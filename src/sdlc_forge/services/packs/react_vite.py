"""React 18 + Vite + TypeScript frontend pack: a single-page app served by nginx in production."""

from __future__ import annotations

import json
from typing import Any, ClassVar

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project
from sdlc_forge.services.packs.frontend_base import COMMON_TEMPLATES, FRONTEND, FrontendPack, validate_page


class ReactVitePack(FrontendPack):
    framework = "react"
    scaffold_name = "react-vite"
    title = "React 18 + Vite + TypeScript (nginx in production)"
    template_dirs = (COMMON_TEMPLATES, "frontend-react-vite")
    once: ClassVar[frozenset[str]] = frozenset({"src/customRoutes.tsx"})
    dev_port = 5173
    build_dir = "dist"
    container_uid = 101  # nginx-unprivileged
    container_resources: ClassVar[dict[str, Any]] = {
        "requests": {"cpu": "20m", "memory": "32Mi"},
        "limits": {"cpu": "200m", "memory": "128Mi"},
    }

    def dev_command(self, port: int) -> list[str]:
        return ["npm", "run", "dev", "--", "--port", str(port), "--strictPort", "--host", "127.0.0.1"]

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
        validate_page(name, route)
        page = workspace.project_path(project.slug, f"{FRONTEND}/src/pages/custom/{name}Page.tsx")
        if page.exists():
            raise SDLCError(f"{workspace.relative(page)} already exists")
        routes = workspace.project_path(project.slug, f"{FRONTEND}/src/customRoutes.tsx")
        text = routes.read_text(encoding="utf-8")
        marker = "  // sdlc-forge:custom-routes"
        if marker not in text:
            raise SDLCError(
                "src/customRoutes.tsx no longer has the '// sdlc-forge:custom-routes' marker; "
                "add the route by hand"
            )
        workspace.write_text(
            page,
            (
                f"// Created by SDLC Forge (frontend_add_page). This page is yours to edit.\n"
                f"export default function {name}Page() {{\n"
                "  return (\n"
                "    <section>\n"
                f"      <h1>{title}</h1>\n"
                '      <p className="muted">Build this page here.</p>\n'
                "    </section>\n"
                "  );\n"
                "}\n"
            ),
        )
        imp = f'import {name}Page from "./pages/custom/{name}Page";\n'
        text = text.replace(
            'import type { ReactElement } from "react";\n',
            'import type { ReactElement } from "react";\n\n' + imp,
            1,
        )
        auth = "true" if auth_required else "false"
        entry = f"  {{ path: {json.dumps(route)}, element: <{name}Page />, auth: {auth} }},\n"
        text = text.replace(marker, entry + marker, 1)
        workspace.write_text(routes, text)
        return {"page": workspace.relative(page), "route": route, "registered_in": workspace.relative(routes)}
