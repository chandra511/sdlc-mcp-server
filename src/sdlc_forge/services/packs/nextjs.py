"""Next.js (App Router) + TypeScript frontend pack: the same generated pages as the React pack, routed by the
file system and served by the Next.js standalone server in production."""

from __future__ import annotations

from typing import Any, ClassVar

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project
from sdlc_forge.services.packs.frontend_base import COMMON_TEMPLATES, FRONTEND, FrontendPack, validate_page


class NextJsPack(FrontendPack):
    framework = "nextjs"
    scaffold_name = "nextjs"
    title = "Next.js 16 (App Router) + TypeScript (standalone Node server in production)"
    template_dirs = (COMMON_TEMPLATES, "frontend-nextjs")
    # not 3000: the local forge (Gitea, deploy/local) listens there
    dev_port = 3100
    build_dir = ".next"
    container_uid = 1000  # the node user of the official image
    container_writable = ("/tmp", "/app/.next/cache")  # noqa: S108 - paths inside the container
    # Next.js renders an empty role="alert" route announcer on every page
    e2e_alerts = r'page.getByRole("alert").filter({ hasText: /\S/ })'
    container_resources: ClassVar[dict[str, Any]] = {
        "requests": {"cpu": "50m", "memory": "128Mi"},
        "limits": {"cpu": "500m", "memory": "384Mi"},
    }

    def container_env(self, backend_url: str) -> dict[str, str]:
        # The /api, /healthz and /readyz route handlers forward to the backend at request time.
        return {"BACKEND_URL": backend_url}

    def dev_command(self, port: int) -> list[str]:
        return ["npm", "run", "dev", "--", "--port", str(port), "--hostname", "127.0.0.1"]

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
        segments = [s for s in route.split("/") if s]
        if segments and segments[0] in ("api", "healthz", "readyz", "login", "register", "_next"):
            raise SDLCError(f"route {route} is reserved by the generated app")
        page = workspace.project_path(project.slug, "/".join([FRONTEND, "src", "app", *segments, "page.tsx"]))
        if page.exists():
            raise SDLCError(f"{workspace.relative(page)} already exists")
        body = (
            "    <section>\n"
            f"      <h1>{title}</h1>\n"
            '      <p className="muted">Build this page here.</p>\n'
            "    </section>\n"
        )
        if auth_required:
            content = (
                '"use client";\n'
                "// Created by SDLC Forge (frontend_add_page). This page is yours to edit.\n"
                'import { RequireAuth } from "@/components/ui";\n\n'
                f"export default function {name}Page() {{\n"
                "  return (\n"
                "    <RequireAuth>\n"
                + "".join(f"  {line}\n" for line in body.splitlines())
                + "    </RequireAuth>\n"
                "  );\n"
                "}\n"
            )
        else:
            content = (
                '"use client";\n'
                "// Created by SDLC Forge (frontend_add_page). This page is yours to edit.\n"
                f"export default function {name}Page() {{\n"
                "  return (\n" + body + "  );\n"
                "}\n"
            )
        workspace.write_text(page, content)
        rel = workspace.relative(page)
        return {"page": rel, "route": route, "registered_in": rel}
