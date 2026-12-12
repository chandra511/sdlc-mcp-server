"""Backend add-ons: background jobs, cache, email and file storage for every backend framework.

Generated code is exercised by the generated projects' own test suites (each add-on brings tests); these
tests check what the tools write, the dependencies and settings they add, and the compose services.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from mcp import Client

from sdlc_forge.app import App

from .test_golden_templates import _generate
from .test_phase3_backend import call, fails

PRESETS = {
    "fastapi": "fastapi-react-postgres",
    "django": "django-react-postgres",
    "express": "express-react-postgres",
}
FILES = {
    "fastapi": {
        "jobs": ["app/jobs/__init__.py", "app/jobs/tasks.py", "app/worker.py", "tests/test_jobs.py"],
        "cache": ["app/core/cache.py", "tests/test_cache.py"],
        "email": ["app/core/email.py", "tests/test_email.py"],
        "storage": ["app/core/storage.py", "tests/test_storage.py", "var/.gitignore"],
    },
    "django": {
        "jobs": ["app/celery.py", "app/jobs/__init__.py", "app/jobs/tasks.py", "tests/test_jobs.py"],
        "cache": ["tests/test_cache.py"],
        "email": ["app/core/email.py", "tests/test_email.py"],
        "storage": ["app/core/storage.py", "tests/test_storage.py", "var/.gitignore"],
    },
    "express": {
        "jobs": [
            "src/jobs/index.ts",
            "src/jobs/tasks.ts",
            "src/worker.ts",
            "src/core/redis.ts",
            "tests/jobs.test.ts",
        ],
        "cache": ["src/core/cache.ts", "src/core/redis.ts", "tests/cache.test.ts"],
        "email": ["src/core/email.ts", "tests/email.test.ts"],
        "storage": ["src/core/storage.ts", "tests/storage.test.ts", "var/.gitignore"],
    },
}
DEPS = {
    "fastapi": ("pyproject.toml", ['"arq>=', '"redis>=', '"boto3>=']),
    "django": ("pyproject.toml", ['"celery>=', '"redis>=', '"django-storages[s3]>=']),
    "express": ("package.json", ['"bullmq"', '"ioredis"', '"nodemailer"', '"@aws-sdk/client-s3"']),
}
TOOLS = [
    ("backend_add_background_jobs", "jobs", {}),
    ("backend_add_cache", "cache", {}),
    ("backend_add_email", "email", {}),
    ("backend_add_file_storage", "storage", {"backend": "s3"}),
]


@pytest.mark.parametrize("framework", list(PRESETS))
async def test_addons_write_files_dependencies_and_settings(app: App, framework: str) -> None:
    async with Client(app.server) as c:
        slug = await _generate(c, PRESETS[framework])
        backend = Path(app.workspace.project_path(slug, "backend"))
        ownership = (backend / "app/core/ownership.py").read_text() if framework == "fastapi" else ""
        dep_file, deps = DEPS[framework]
        before = (backend / dep_file).read_text()
        assert not any(d in before for d in deps if "redis" not in d)  # auth already brings the Redis client

        preview = await call(c, "backend_add_cache", project=slug, dry_run=True)
        assert preview["enabled"] == ["cache"]
        assert not (backend / FILES[framework]["cache"][0]).exists()
        assert not (await call(c, "project_get", project=slug))["stack"]["backend"].get("features")

        for tool, feature, extra in TOOLS:
            out = await call(c, tool, project=slug, **extra)
            assert out["feature"] == feature and out["framework"] == framework
            assert out["settings"] and out["next_steps"]
            for rel in FILES[framework][feature]:
                assert (backend / rel).is_file(), rel
        assert out["enabled"] == ["cache", "email", "jobs", "storage"] and out["backend"] == "s3"
        assert (await call(c, "backend_add_cache", project=slug))["already_enabled"]

        text = (backend / dep_file).read_text()
        assert all(d in text for d in deps), text
        if framework == "express":
            pkg = json.loads(text)
            assert pkg["scripts"]["worker"] == "node dist/worker.js"
            assert "@types/nodemailer" in pkg["devDependencies"]
        env_example = (backend / ".env.example").read_text()
        for var in (
            "EMAIL_BACKEND=console",
            "STORAGE_BACKEND=s3",
            "S3_BUCKET=",
            "CACHE_DEFAULT_TTL=300",
            "REDIS_URL",
        ):
            assert var in env_example
        if framework == "django":
            settings = (backend / "app/settings.py").read_text()
            assert "CELERY_TASK_ALWAYS_EAGER" in settings and "storages.backends.s3.S3Storage" in settings
            assert "EMAIL_BACKENDS" in settings and "RedisCache" in settings
        if framework == "fastapi":
            config = (backend / "app/core/config.py").read_text()
            assert "email_backend" in config and "storage_backend" in config and "jobs_eager" in config
            # regenerating keeps the record-ownership rules the design filled in
            assert (backend / "app/core/ownership.py").read_text() == ownership
        assert "mkdir -p /app/var/uploads" not in (backend / "Dockerfile").read_text()  # s3, no folder

        # the tasks module is the developer's: later runs leave it alone
        tasks = backend / ("src/jobs/tasks.ts" if framework == "express" else "app/jobs/tasks.py")
        tasks.write_text(tasks.read_text() + "\n// edited\n" if framework == "express" else "# edited\n")
        await call(c, "backend_add_background_jobs", project=slug)
        assert "edited" in tasks.read_text()


async def test_compose_gets_redis_worker_and_uploads(app: App) -> None:
    async with Client(app.server) as c:
        slug = await _generate(c, "fastapi-react-postgres")
        await call(c, "compose_generate", project=slug, envs=["staging"])
        compose = Path(app.workspace.project_path(slug, "deploy/compose.yaml"))
        before = yaml.safe_load(compose.read_text())
        assert "redis" not in before["services"] and "worker" not in before["services"]
        assert "SMTP_HOST" not in before["services"]["backend"]["environment"]

        await call(c, "backend_add_background_jobs", project=slug)
        await call(c, "backend_add_email", project=slug)
        await call(c, "backend_add_file_storage", project=slug)
        assert (
            "mkdir -p /app/var/uploads"
            in Path(app.workspace.project_path(slug, "backend/Dockerfile")).read_text()
        )
        await call(c, "compose_generate", project=slug, envs=["staging"])
        doc = yaml.safe_load(compose.read_text())
        services = doc["services"]
        assert services["redis"]["image"].startswith("redis:")
        worker = services["worker"]
        assert worker["command"] == ["arq", "app.worker.WorkerSettings"]
        assert worker["healthcheck"] == {"disable": True} and worker["read_only"] is True
        assert worker["depends_on"]["redis"] == {"condition": "service_healthy"}
        env = services["backend"]["environment"]
        assert env["REDIS_URL"] == "redis://redis:6379/0" and env["SMTP_PASSWORD"] == "${SMTP_PASSWORD:-}"
        assert env["STORAGE_BACKEND"] == "${STORAGE_BACKEND:-local}" and worker["environment"] == env
        assert services["backend"]["volumes"] == ["uploads:/app/var/uploads"] == worker["volumes"]
        assert "uploads" in doc["volumes"]


async def test_addon_guard_rails(app: App) -> None:
    async with Client(app.server) as c:
        slug = (await call(c, "project_create", name="Bare", init_git=False))["slug"]
        assert "backend_scaffold" in await fails(c, "backend_add_cache", project=slug)
        await call(c, "backend_scaffold", project=slug, db_engine="sqlite")
        out = await call(c, "backend_add_email", project=slug)  # no data model yet: framework files only
        assert out["enabled"] == ["email"]
        assert Path(app.workspace.project_path(slug, "backend/app/core/email.py")).is_file()
        msg = await fails(c, "backend_add_file_storage", project=slug, backend="ftp")
        assert "local" in msg and "s3" in msg
