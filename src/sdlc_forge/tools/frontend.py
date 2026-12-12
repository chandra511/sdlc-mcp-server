"""Frontend toolset: a web app generated from the API contract and data model by the project's frontend pack
(React + Vite or Next.js, chosen by the stack preset)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import frontend as svc
from sdlc_forge.services import frontend_parts as parts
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
        """Create frontend/ with the project's frontend pack: React 18 + Vite + TypeScript with React Router
        (preset *-react-*), or Next.js App Router + TypeScript (preset *-nextjs-*); both use TanStack Query.
        Either way: a typed API client generated from the OpenAPI contract (types.ts, endpoints.ts); entity
        metadata from the data model that drives accessible list / detail / create / edit pages with
        validation and server error display; sign-in and registration with token refresh when the backend
        has auth; pages and actions hidden when the user's role can't use them; Vitest + Testing Library
        tests; a Playwright end-to-end test that runs the real backend; ESLint; a production Dockerfile
        (nginx for React, the Next.js standalone server for Next.js) with the same CSP and security headers
        and a same-origin /api proxy."""
        with app.db.session() as s:
            return svc.scaffold(s, app.workspace, get_project(s, project), dry_run=dry_run, force=force)

    @ts.tool("frontend", title="Regenerate frontend code from the design")
    def frontend_generate(project: str, dry_run: bool = False, force: bool = False) -> dict[str, Any]:
        """Regenerate the API types and client, entity metadata and app config after the data model or API
        design changed. Files you edited are kept and reported as conflicts unless force=true;
        src/customRoutes.tsx (React) and your own pages are never touched."""
        with app.db.session() as s:
            return svc.generate(s, app.workspace, get_project(s, project), dry_run=dry_run, force=force)

    @ts.tool("frontend", title="Add a custom page")
    def frontend_add_page(
        project: str, name: str, route: str, title: str = "", auth_required: bool = True
    ) -> dict[str, Any]:
        """Add a page you own for screens beyond the generated list/detail/form pages (e.g. a dashboard or
        report). React: src/pages/custom/<Name>Page.tsx, registered in src/customRoutes.tsx. Next.js:
        src/app/<route>/page.tsx (file-system routing)."""
        return svc.add_page(
            app.workspace,
            _project(project),
            name=name,
            route=route,
            title=title or name,
            auth_required=auth_required,
        )

    @ts.tool("frontend", title="Add a component")
    def frontend_add_component(
        project: str, name: str, props: list[dict[str, Any]] | None = None, description: str = ""
    ) -> dict[str, Any]:
        """Add a presentational component you own, with a Vitest + Testing Library test:
        src/components/custom/<Name>.tsx and <Name>.test.tsx (React and Next.js). props: [{"name":
        "price", "type": "string|number|boolean|node|callback|string[]", "required": true}]; callbacks become
        buttons the test clicks. Written once: later runs never overwrite them."""
        with app.db.session() as s:
            p = get_project(s, project)
            return parts.add_component(
                app.workspace, p, name=name, props=list(props or []), description=description
            )

    @ts.tool("frontend", title="Add a form")
    def frontend_add_form(
        project: str, entity: str, operation: Literal["create", "update"] = "create"
    ) -> dict[str, Any]:
        """Add a typed form for an entity's create or update API: react-hook-form with a zod schema built
        from the field rules of the data model (required, max length, enum values, email/url/number types),
        accessible labels and error messages, and tests for validation and submission. Writes
        src/components/forms/<Entity>Form.tsx (or <Entity>EditForm.tsx) once, and adds react-hook-form,
        @hookform/resolvers and zod to package.json (run frontend_install). The caller passes onSubmit,
        e.g. the generated API client's create function."""
        with app.db.session() as s:
            p = get_project(s, project)
            return parts.add_form(s, app.workspace, p, entity=entity, operation=operation)

    @ts.tool("frontend", title="Install frontend dependencies")
    async def frontend_install(project: str) -> dict[str, Any]:
        """npm install in frontend/ (needs access to the npm registry; takes a minute or two)."""
        return await svc.install(app.workspace, app.runner, _project(project))

    @ts.tool("frontend", title="Type-check and build the frontend")
    async def frontend_build(project: str) -> dict[str, Any]:
        """Type-check plus the production build (frontend/dist for React, frontend/.next for Next.js),
        with its size."""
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
        and seeded) and the app (the Vite dev server, or the Next.js production build): sign up, browse every
        list and create every entity the default role may create. install_browser downloads Chromium the
        first time (about 150 MB)."""
        return await svc.e2e(app.workspace, app.runner, _project(project), install_browser=install_browser)

    @ts.tool("frontend", title="Start the frontend dev server")
    def frontend_run(project: str, port: int | None = None, backend_url: str | None = None) -> dict[str, Any]:
        """Start the dev server (Vite, default port 5173, or next dev, default port 3100) on 127.0.0.1:<port>
        in the background. /api is proxied to the backend (default http://127.0.0.1:8000; start it with
        backend_run)."""
        p = _project(project)
        return svc.run(
            app.workspace, app.procs, p, port=port or svc.pack(p).dev_port, backend_url=backend_url
        )

    @ts.tool("frontend", title="Stop the frontend dev server", idempotent=True)
    def frontend_stop(project: str) -> dict[str, Any]:
        """Stop the dev server started by frontend_run."""
        return app.procs.stop(f"{_project(project).slug}:frontend")
