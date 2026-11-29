"""Frontend toolset: React + Vite + TypeScript app generated from the API contract and data model."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sdlc_forge.services import frontend as svc
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App


def register(app: App) -> None:
    ts = app.toolsets

    def _project(slug: str) -> Any:
        with app.db.session() as s:
            return get_project(s, slug)

    @ts.tool("frontend", title="Scaffold the frontend")
    def frontend_scaffold(project: str, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """Create frontend/: React 18 + Vite + TypeScript with React Router and TanStack Query; a typed API
        client generated from the OpenAPI contract (types.ts, endpoints.ts); entity metadata from the data
        model that drives accessible list / detail / create / edit pages with validation and server error
        display; sign-in and registration with token refresh when the backend has auth; pages and actions
        hidden when the user's role can't use them; Vitest + Testing Library tests; a Playwright end-to-end
        test that runs the real backend; ESLint; a Dockerfile serving the build with nginx (CSP and security
        headers, /api proxy)."""
        with app.db.session() as s:
            return svc.scaffold(s, app.workspace, get_project(s, project), dry_run=dry_run, force=force)

    @ts.tool("frontend", title="Regenerate frontend code from the design")
    def frontend_generate(project: str, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """Regenerate the API types and client, entity metadata and app config after the data model or API
        design changed. Files you edited are kept and reported as conflicts unless force=true;
        src/customRoutes.tsx and your own pages are never touched."""
        with app.db.session() as s:
            return svc.generate(s, app.workspace, get_project(s, project), dry_run=dry_run, force=force)

    @ts.tool("frontend", title="Add a custom page")
    def frontend_add_page(
        project: str, name: str, route: str, title: str = "", auth_required: bool = True
    ) -> dict[str, Any]:
        """Create src/pages/custom/<Name>Page.tsx and register its route in src/customRoutes.tsx (for screens
        beyond the generated list/detail/form pages, e.g. a dashboard or report)."""
        return svc.add_page(
            app.workspace,
            _project(project),
            name=name,
            route=route,
            title=title or name,
            auth_required=auth_required,
        )

    @ts.tool("frontend", title="Install frontend dependencies")
    async def frontend_install(project: str) -> dict[str, Any]:
        """npm install in frontend/ (needs access to the npm registry; takes a minute or two)."""
        return await svc.install(app.workspace, app.runner, _project(project))

    @ts.tool("frontend", title="Type-check and build the frontend")
    async def frontend_build(project: str) -> dict[str, Any]:
        """tsc type-check plus the production build (frontend/dist), with its size."""
        return await svc.build(app.workspace, app.runner, _project(project))

    @ts.tool("frontend", title="Lint the frontend", read_only=True)
    async def frontend_lint(project: str) -> dict[str, Any]:
        """ESLint (TypeScript and React hooks rules) over the frontend."""
        return await svc.lint(app.workspace, app.runner, _project(project))

    @ts.tool("frontend", title="Run frontend unit tests")
    async def frontend_test(project: str) -> dict[str, Any]:
        """Vitest + Testing Library: the API client, form handling and permissions, and the list and create
        pages of every entity (with a mocked API). Returns pass/fail counts and failures."""
        return await svc.test(app.workspace, app.runner, _project(project))

    @ts.tool("frontend", title="Run end-to-end tests")
    async def frontend_e2e(project: str, install_browser: bool = True) -> dict[str, Any]:
        """Playwright end-to-end test in Chromium against the real backend (fresh SQLite database, migrated
        and seeded) and the Vite dev server: sign up, browse every list and create every entity the default
        role may create. install_browser downloads Chromium the first time (about 150 MB)."""
        return await svc.e2e(app.workspace, app.runner, _project(project), install_browser=install_browser)

    @ts.tool("frontend", title="Start the frontend dev server")
    def frontend_run(project: str, port: int = 5173, backend_url: str | None = None) -> dict[str, Any]:
        """Start Vite on 127.0.0.1:<port> in the background. /api is proxied to the backend (default
        http://127.0.0.1:8000; start it with backend_run)."""
        return svc.run(app.workspace, app.procs, _project(project), port=port, backend_url=backend_url)

    @ts.tool("frontend", title="Stop the frontend dev server", idempotent=True)
    def frontend_stop(project: str) -> dict[str, Any]:
        """Stop the Vite dev server started by frontend_run."""
        return app.procs.stop(f"{_project(project).slug}:frontend")
