"""The Next.js frontend pack (presets fastapi-, django- and express-nextjs-postgres).

The fast tests generate the Bakery design with the Next.js pack and check it statically: the same generated
API client and entity metadata as the React pack, the App Router pages, security headers, custom pages, and
that compose, Helm and CI take their frontend settings from the pack.
``test_nextjs_frontend_works_end_to_end`` installs from npm and PyPI, then lints, type-checks, unit-tests and
builds the app and runs the Playwright test against the live FastAPI and Express backends
(``SDLC_SLOW_TESTS=1``).
``test_nextjs_deploys_with_compose`` also needs a running Docker engine.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App

from .test_phase3_backend import ENTITIES, call, fails
from .test_phase6_delivery import _docker_running

PRESET = "fastapi-nextjs-postgres"
DESIGN_FILES = (
    "src/api/types.ts",
    "src/api/endpoints.ts",
    "src/api/auth.ts",
    "src/entities.meta.json",
    "src/entities.ts",
    "src/app.config.json",
)


async def _design(c: Client, preset: str, name: str) -> str:
    """The Bakery design (tests/integration/test_phase3_backend.py ENTITIES) under a given preset."""
    slug = (await call(c, "project_create", name=name, init_git=False, stack_preset=preset))["slug"]
    await call(c, "data_model_define", project=slug, entities=ENTITIES)
    await call(c, "api_crud_design", project=slug, entity="Order")
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["list", "get"], auth_required=False
    )
    await call(
        c, "api_crud_design", project=slug, entity="Product", operations=["create", "delete"], roles=["staff"]
    )
    await call(c, "api_crud_design", project=slug, entity="Tag")
    return slug


async def _scaffold(c: Client, preset: str = PRESET, name: str = "Bakery") -> str:
    slug = await _design(c, preset, name)
    await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
    await call(c, "backend_add_auth", project=slug)
    return slug


async def test_nextjs_frontend_generated_from_design(app: App) -> None:
    async with Client(app.server) as c:
        presets = (await call(c, "stack_presets_list"))["presets"]
        assert presets[PRESET]["frontend"]["framework"] == "nextjs"
        assert presets["django-nextjs-postgres"]["backend"]["framework"] == "django"

        react_slug = await _scaffold(c, "fastapi-react-postgres", "Bakery React")
        await call(c, "frontend_scaffold", project=react_slug)
        slug = await _scaffold(c)
        out = await call(c, "frontend_scaffold", project=slug)
        assert out["pack"]["framework"] == "nextjs" and out["generated"]["auth"] is True
        assert {e["name"] for e in out["generated"]["entities"]} == {"Order", "Product", "Tag"}
        root = app.workspace.project_dir(slug)
        fe = root / "frontend"
        for f in (
            "package.json",
            "next.config.ts",
            "tsconfig.json",
            "vitest.config.ts",
            "eslint.config.js",
            "playwright.config.ts",
            "Dockerfile",
            ".dockerignore",
            ".gitignore",
            "e2e/app.spec.ts",
            "e2e/start-backend.mjs",
            "e2e/start-frontend.mjs",
            "src/proxy.ts",
            "src/security.ts",
            "src/app/layout.tsx",
            "src/app/page.tsx",
            "src/app/login/page.tsx",
            "src/app/register/page.tsx",
            "src/app/[entity]/page.tsx",
            "src/app/[entity]/new/page.tsx",
            "src/app/[entity]/[id]/page.tsx",
            "src/app/[entity]/[id]/edit/page.tsx",
            "src/app/api/[...path]/route.ts",
            "src/app/healthz/route.ts",
            "src/views/EntityPages.tsx",
            "src/views/EntityPages.test.tsx",
            "src/components/FieldInput.tsx",
        ):
            assert (fe / f).is_file(), f
        for f in ("nginx.conf", "vite.config.ts", "index.html", "src/App.tsx", "src/pages"):
            assert not (fe / f).exists(), f
        package = (fe / "package.json").read_text(encoding="utf-8")
        assert '"name": "bakery-frontend"' in package and '"next": "^16' in package
        assert "react-router" not in package and '"vitest"' in package
        assert 'output: "standalone"' in (fe / "next.config.ts").read_text(encoding="utf-8")

        # The design-driven files are the React pack's, byte for byte.
        react_fe = app.workspace.project_dir(react_slug) / "frontend"
        for f in DESIGN_FILES[:-1]:  # app.config.json carries the (different) project name
            assert (fe / f).read_text(encoding="utf-8") == (react_fe / f).read_text(encoding="utf-8"), f
        assert "export function listOrders(" in (fe / "src/api/endpoints.ts").read_text(encoding="utf-8")

        # Same security headers as the React pack's nginx.conf, with a nonce for Next.js' inline scripts.
        nginx = (react_fe / "nginx.conf").read_text(encoding="utf-8")
        security = (fe / "src/security.ts").read_text(encoding="utf-8")
        for header in (
            "X-Content-Type-Options",
            "X-Frame-Options",
            "Referrer-Policy",
            "Permissions-Policy",
            "Cross-Origin-Opener-Policy",
            "Cross-Origin-Embedder-Policy",
            "Cross-Origin-Resource-Policy",
        ):
            assert header in nginx and f'"{header}"' in security, header
        for directive in ("default-src 'self'", "frame-ancestors 'none'", "object-src 'none'", "form-action"):
            assert directive in nginx and directive in security
        assert "'strict-dynamic'" in security and 'matcher: "/:path*"' in (fe / "src/proxy.ts").read_text(
            encoding="utf-8"
        )
        docker = (fe / "Dockerfile").read_text(encoding="utf-8")
        assert "USER node" in docker and "HEALTHCHECK" in docker and ".next/standalone" in docker

        # Regeneration is idempotent; custom pages are file-system routes the user owns.
        again = await call(c, "frontend_generate", project=slug)
        assert again["created"] == [] and again["updated"] == [] and again["conflicts"] == []
        page = await call(c, "frontend_add_page", project=slug, name="Reports", route="/reports/monthly")
        assert page["page"].endswith("frontend/src/app/reports/monthly/page.tsx")
        text = (fe / "src/app/reports/monthly/page.tsx").read_text(encoding="utf-8")
        assert text.startswith('"use client";') and "<RequireAuth>" in text and "<h1>Reports</h1>" in text
        await call(c, "frontend_add_page", project=slug, name="About", route="/about", auth_required=False)
        assert "RequireAuth" not in (fe / "src/app/about/page.tsx").read_text(encoding="utf-8")
        assert "already exists" in await fails(
            c, "frontend_add_page", project=slug, name="Reports", route="/reports/monthly"
        )
        assert "reserved" in await fails(c, "frontend_add_page", project=slug, name="Api", route="/api/x")
        regen = await call(c, "frontend_generate", project=slug)
        assert (
            regen["conflicts"] == []
            and (fe / "src/app/reports/monthly/page.tsx").read_text(encoding="utf-8") == text
        )

        # Shared delivery tooling takes the frontend's runtime needs from the pack.
        await call(c, "compose_generate", project=slug)
        compose = yaml.safe_load((root / "deploy/compose.yaml").read_text(encoding="utf-8"))
        front = compose["services"]["frontend"]
        assert front["environment"] == {"BACKEND_URL": "http://backend:8000"}
        assert front["tmpfs"] == ["/tmp", "/app/.next/cache"] and front["read_only"] is True
        assert front["ports"][0].endswith(":8080")
        helm = await call(c, "k8s_manifests_generate", project=slug, host="shop.example.com")
        chart = root / helm["chart"]
        deployment = (chart / "templates/frontend.yaml").read_text(encoding="utf-8")
        assert '{name: BACKEND_URL, value: "http://{{ .Release.Name }}-backend:8000"}' in deployment
        assert "{name: writable-1, mountPath: /app/.next/cache}" in deployment
        values = yaml.safe_load((chart / "values.yaml").read_text(encoding="utf-8"))
        assert values["frontend"]["resources"]["limits"]["memory"] == "384Mi"
        await call(c, "ci_generate", project=slug)
        ci = yaml.safe_load((root / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
        steps = [s.get("run") for s in ci["jobs"]["frontend"]["steps"]]
        assert steps[-4:] == ["npm run lint", "npm run typecheck", "npm test", "npm run build"]


async def test_nextjs_with_django_backend(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _scaffold(c, "django-nextjs-postgres")
        await call(c, "frontend_scaffold", project=slug)
        starter = (app.workspace.project_dir(slug) / "frontend/e2e/start-backend.mjs").read_text(
            encoding="utf-8"
        )
        assert '["manage.py", "migrate", "--noinput"]' in starter


async def test_nextjs_with_express_backend(app: App) -> None:
    async with Client(app.server) as c:
        presets = (await call(c, "stack_presets_list"))["presets"]
        assert presets["express-nextjs-postgres"]["backend"]["framework"] == "express"
        assert presets["express-nextjs-postgres"]["frontend"]["framework"] == "nextjs"
        slug = await _scaffold(c, "express-nextjs-postgres")
        await call(c, "frontend_scaffold", project=slug)
        root = app.workspace.project_dir(slug)
        starter = (root / "frontend/e2e/start-backend.mjs").read_text(encoding="utf-8")
        assert "{{" not in starter and "src/db/cli.ts" in starter  # Knex migrations through the Node runtime
        assert (root / "frontend/src/proxy.ts").is_file() and (root / "backend/src/app.ts").is_file()


def _ok(step: dict[str, Any]) -> bool:
    return bool(step.get("ok"))


@pytest.mark.skipif(
    not os.environ.get("SDLC_SLOW_TESTS"), reason="set SDLC_SLOW_TESTS=1 (installs from npm/PyPI)"
)
@pytest.mark.parametrize("preset", [PRESET, "express-nextjs-postgres"])
async def test_nextjs_frontend_works_end_to_end(app: App, preset: str) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _scaffold(c, preset)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        steps: dict[str, Any] = {}
        for tool in ("frontend_install", "frontend_lint", "frontend_test", "frontend_build", "frontend_e2e"):
            steps[tool] = await call(c, tool, project=slug)
            assert _ok(steps[tool]), (tool, steps[tool].get("output_tail"), steps[tool].get("results"))
        assert steps["frontend_lint"]["problems"] == 0
        unit = steps["frontend_test"]["results"]
        assert unit["failed"] == 0 and unit["total"] >= 15, unit
        assert steps["frontend_build"]["dist"]["dir"] == ".next"
        assert steps["frontend_e2e"]["results"]["passed"] == 1
        typecheck = await call(c, "quality_typecheck", project=slug, target="frontend")
        assert typecheck["frontend"]["ok"], typecheck
        # The build must not rewrite the generated tsconfig (that would show up as a hand edit).
        regen = await call(c, "frontend_generate", project=slug)
        assert regen["conflicts"] == [], regen


@pytest.mark.skipif(
    not (os.environ.get("SDLC_SLOW_TESTS") and _docker_running()),
    reason="needs SDLC_SLOW_TESTS=1 and a running Docker engine",
)
async def test_nextjs_deploys_with_compose(app: App) -> None:
    async with Client(app.server, read_timeout_seconds=3600) as c:
        slug = await _scaffold(c)
        assert (await call(c, "backend_install", project=slug))["ok"]
        assert (await call(c, "db_migration_create", project=slug, message="initial schema"))["ok"]
        await call(c, "frontend_scaffold", project=slug)
        assert (await call(c, "frontend_install", project=slug))["ok"]
        await call(c, "compose_generate", project=slug)
        env, port = "staging", "18084"
        await call(c, "config_set", project=slug, env=env, key="PUBLIC_PORT", value=port)
        await call(c, "secrets_bootstrap", project=slug, env=env)

        async def down() -> None:
            g = await call(c, "env_down", project=slug, env=env, remove_volumes=True)
            if g.get("status") == "confirmation_required":
                await call(
                    c,
                    "env_down",
                    project=slug,
                    env=env,
                    remove_volumes=True,
                    confirm_token=g["confirm_token"],
                )

        await down()
        try:
            dep = await call(c, "deploy", project=slug, env=env)
            assert dep["ok"], dep
            health = await call(c, "env_health", project=slug, env=env)
            assert health["healthy"], health
            smoke = await call(c, "smoke_test", project=slug, base_url=f"http://127.0.0.1:{port}")
            assert smoke["ok"], smoke
            headers = await call(c, "security_headers_check", project=slug, url=f"http://127.0.0.1:{port}/")
            assert headers["ok"] and headers["issues"] == [], headers
            csp = headers["present"]["content-security-policy"]
            assert "'nonce-" in csp and "'strict-dynamic'" in csp and "unsafe" not in csp
        finally:
            await down()
