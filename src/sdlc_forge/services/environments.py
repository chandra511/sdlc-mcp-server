"""Environments: configuration (12-factor), encrypted secrets, feature flags, rendering env files, bringing a
Docker Compose environment up or down, and health."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Deployment, Environment, Project, Secret
from sdlc_forge.services import containers
from sdlc_forge.services.common import NotFoundError, to_dict

_NAME = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_SECRETISH = re.compile(r"(PASSWORD|SECRET|TOKEN|PRIVATE|API_KEY|CREDENTIAL)")
# Values the compose provider needs before an environment can start.
REQUIRED_SECRETS = ("POSTGRES_PASSWORD", "SECRET_KEY")
COMPOSE_ENVS_EXCLUDED = {"dev"}  # dev runs from backend/.env with backend_run / frontend_run


def get_env(s: Session, project: Project, name: str) -> Environment:
    env = s.scalar(select(Environment).where(Environment.project_id == project.id, Environment.name == name))
    if env is None:
        known = ", ".join(e.name for e in project.environments) or "none"
        raise NotFoundError(f"no environment {name!r} (environments: {known})")
    return env


def env_dict(s: Session, env: Environment) -> dict[str, Any]:
    d = to_dict(env, exclude=("project_id",))
    d["secrets"] = [
        {
            "name": x.name,
            "fingerprint": x.fingerprint,
            "source": x.source,
            "updated_at": x.updated_at.isoformat(),
        }
        for x in _secrets(s, env)
    ]
    last = s.scalar(
        select(Deployment)
        .where(Deployment.environment_id == env.id)
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    d["last_deployment"] = (
        None
        if last is None
        else {
            "id": last.id,
            "version": last.version,
            "status": last.status,
            "at": last.created_at.isoformat(),
        }
    )
    return d


def _secrets(s: Session, env: Environment) -> list[Secret]:
    return list(s.scalars(select(Secret).where(Secret.environment_id == env.id).order_by(Secret.name)))


def create(
    s: Session,
    project: Project,
    *,
    name: str,
    provider: str,
    url: str | None,
    protected: bool,
    promotion_order: int | None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,20}", name):
        raise SDLCError("environment names are lowercase letters, digits and '-' (e.g. qa, uat-2)")
    if s.scalar(select(Environment).where(Environment.project_id == project.id, Environment.name == name)):
        raise SDLCError(f"environment {name!r} already exists")
    from sdlc_forge.services.providers import PROVIDERS

    if provider not in PROVIDERS:
        raise SDLCError(f"provider must be one of {', '.join(PROVIDERS)}")
    order = (
        promotion_order
        if promotion_order is not None
        else max((e.promotion_order for e in project.environments), default=-1) + 1
    )
    env = Environment(
        project_id=project.id,
        name=name,
        provider=provider,
        url=url,
        protected=protected,
        promotion_order=order,
        config={},
    )
    s.add(env)
    s.flush()
    return env_dict(s, env)


def config_set(s: Session, project: Project, env_name: str, key: str, value: str | None) -> dict[str, Any]:
    env = get_env(s, project, env_name)
    if not _NAME.match(key):
        raise SDLCError("config keys are UPPER_SNAKE_CASE, e.g. LOG_LEVEL")
    if _SECRETISH.search(key):
        raise SDLCError(f"{key} looks like a secret; store it with secret_set or secret_generate instead")
    cfg = dict(env.config or {})
    values = dict(cfg.get("values") or {})
    if value is None:
        values.pop(key, None)
    else:
        values[key] = value
    cfg["values"] = values
    env.config = cfg
    s.flush()
    return {"env": env_name, "values": values}


def config_diff(s: Session, project: Project, a: str, b: str) -> dict[str, Any]:
    ea, eb = get_env(s, project, a), get_env(s, project, b)
    va, vb = dict((ea.config or {}).get("values") or {}), dict((eb.config or {}).get("values") or {})
    sa = {x.name: x.fingerprint for x in _secrets(s, ea)}
    sb = {x.name: x.fingerprint for x in _secrets(s, eb)}
    return {
        "config": {
            "only_in_" + a: sorted(va.keys() - vb.keys()),
            "only_in_" + b: sorted(vb.keys() - va.keys()),
            "different": sorted(k for k in va.keys() & vb.keys() if va[k] != vb[k]),
        },
        "secrets": {
            "only_in_" + a: sorted(sa.keys() - sb.keys()),
            "only_in_" + b: sorted(sb.keys() - sa.keys()),
            "same_value": sorted(k for k in sa.keys() & sb.keys() if sa[k] == sb[k]),
        },
        "note": "Secrets with the same value in two environments are usually a mistake (e.g. staging and "
        "prod "
        "sharing a SECRET_KEY).",
    }


def flag_set(s: Session, project: Project, env_name: str, flag: str, enabled: bool) -> dict[str, Any]:
    if not re.fullmatch(r"[a-z][a-z0-9_]{1,40}", flag):
        raise SDLCError("flag names are lower_snake_case")
    env = get_env(s, project, env_name)
    cfg = dict(env.config or {})
    flags = dict(cfg.get("flags") or {})
    flags[flag] = enabled
    cfg["flags"] = flags
    env.config = cfg
    s.flush()
    return {
        "env": env_name,
        "flags": flags,
        "note": f"Rendered as FEATURE_{flag.upper()}=true|false in the environment's env file; read it in "
        "the backend settings.",
    }


# ---- secrets --------------------------------------------------------------------------------------


def secret_put(
    s: Session, vault: Vault, project: Project, env_name: str, name: str, value: str, source: str
) -> dict[str, Any]:
    env = get_env(s, project, env_name)
    if not _NAME.match(name):
        raise SDLCError("secret names are UPPER_SNAKE_CASE, e.g. SECRET_KEY")
    if not value or len(value) > 10_000 or "\n" in value:
        raise SDLCError("secret values must be one line, 1-10000 characters")
    existing = s.scalar(select(Secret).where(Secret.environment_id == env.id, Secret.name == name))
    if existing is None:
        existing = Secret(environment_id=env.id, name=name)
        s.add(existing)
    else:
        existing.rotated_at = datetime.now(UTC)
    existing.ciphertext = vault.encrypt(value)
    existing.fingerprint = vault.fingerprint(value)
    existing.source = source
    s.flush()
    return {
        "env": env_name,
        "name": name,
        "fingerprint": existing.fingerprint,
        "source": source,
        "rotated": existing.rotated_at is not None,
    }


def secret_delete(s: Session, project: Project, env_name: str, name: str) -> dict[str, Any]:
    env = get_env(s, project, env_name)
    existing = s.scalar(select(Secret).where(Secret.environment_id == env.id, Secret.name == name))
    if existing is None:
        raise NotFoundError(f"no secret {name} in {env_name}")
    s.delete(existing)
    s.flush()
    return {"deleted": name, "env": env_name}


def secrets_bootstrap(s: Session, vault: Vault, project: Project, env_name: str) -> dict[str, Any]:
    env = get_env(s, project, env_name)
    have = {x.name for x in _secrets(s, env)}
    created = []
    for name in REQUIRED_SECRETS:
        if name not in have:
            secret_put(
                s,
                vault,
                project,
                env_name,
                name,
                vault.generate(48 if name == "SECRET_KEY" else 32),
                "generated",
            )
            created.append(name)
    return {
        "env": env_name,
        "generated": created,
        "already_set": sorted(have & set(REQUIRED_SECRETS)),
        "note": "Values were generated randomly and stored encrypted; nobody has seen them.",
    }


# ---- rendering and running ---------------------------------------------------------------------------


def compose_files(workspace: Workspace, project: Project, env_name: str) -> tuple[Path, Path]:
    root = workspace.project_dir(project.slug)
    base, override = root / "deploy" / "compose.yaml", root / "deploy" / f"compose.{env_name}.yaml"
    if not base.is_file() or not override.is_file():
        raise SDLCError(
            f"deploy/compose.yaml and deploy/compose.{env_name}.yaml are needed; run compose_generate "
            f"with envs including {env_name!r}"
        )
    return base, override


def env_file(workspace: Workspace, project: Project, env_name: str) -> Path:
    return workspace.project_path(project.slug, f"deploy/env/{env_name}.env")


def render(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    project: Project,
    env_name: str,
    *,
    image_tag: str | None = None,
) -> dict[str, Any]:
    if env_name in COMPOSE_ENVS_EXCLUDED:
        raise SDLCError(
            "dev runs from backend/.env (backend_run / frontend_run); compose environments are e.g. "
            "staging and prod"
        )
    env = get_env(s, project, env_name)
    secrets_ = {x.name: x for x in _secrets(s, env)}
    missing = [n for n in REQUIRED_SECRETS if n not in secrets_]
    if missing:
        raise SDLCError(
            f"{env_name} is missing secrets {missing}; run secrets_bootstrap (random values) or secret_set"
        )
    cfg = dict(env.config or {})
    name = containers.db_name(project)
    port = str(cfg.get("values", {}).get("PUBLIC_PORT") or containers.ENV_PORTS.get(env_name, 8090))
    values = {
        "COMPOSE_PROJECT_NAME": f"{project.slug}-{env_name}",
        # the app network, for sidecar stacks (monitoring, backups) that join it
        "APP_NETWORK": f"{project.slug}-{env_name}_internal",
        "ENVIRONMENT": env_name,
        "REGISTRY": "local",
        "IMAGE_TAG": image_tag or cfg.get("image_tag") or project.version,
        "PUBLIC_PORT": port,
        "PUBLIC_BIND": "127.0.0.1",
        "POSTGRES_USER": name,
        "POSTGRES_DB": name,
        "CORS_ORIGINS": json.dumps([env.url.rstrip("/")] if env.url else [f"http://127.0.0.1:{port}"]),
        **{k: v for k, v in (cfg.get("values") or {}).items()},
        **{f"FEATURE_{k.upper()}": "true" if v else "false" for k, v in (cfg.get("flags") or {}).items()},
    }
    from sdlc_forge.services import bluegreen

    if bluegreen.enabled(env):  # blue-green and canary: two colors behind the edge
        values.update(bluegreen.render_values(env, values["IMAGE_TAG"]))
    for key, secret in secrets_.items():
        values[key] = vault.decrypt(secret.ciphertext)
    lines = [f"# Rendered by SDLC Forge for {env_name}. Contains secrets: never commit or share this file."]
    lines += [f"{k}={v}" for k, v in values.items()]
    path = env_file(workspace, project, env_name)
    workspace.write_text(path, "\n".join(lines) + "\n")
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    if not env.url:
        env.url = f"http://127.0.0.1:{port}"
    return {
        "env": env_name,
        "file": workspace.relative(path),
        "url": env.url,
        "keys": sorted(values),
        "secrets": sorted(secrets_),
    }


def _compose_args(workspace: Workspace, project: Project, env_name: str) -> list[str]:
    from sdlc_forge.services import bluegreen

    base, override = compose_files(workspace, project, env_name)
    env = next((e for e in project.environments if e.name == env_name), None)
    files = (
        [str(base.parent / bluegreen.FILE)] if bluegreen.enabled(env) else [str(base), "-f", str(override)]
    )
    return [
        "docker",
        "compose",
        "-p",
        f"{project.slug}-{env_name}",
        "-f",
        *files,
        "--env-file",
        str(env_file(workspace, project, env_name)),
    ]


async def compose(
    runner: Runner,
    workspace: Workspace,
    project: Project,
    env_name: str,
    *args: str,
    timeout: float = 900,
    confirmed: bool = False,
) -> Any:
    """Run docker compose for an environment: locally, or on its host over SSH for the ssh-vm provider."""
    env = next((e for e in project.environments if e.name == env_name), None)
    if env is not None and env.provider == "ssh-vm":
        from sdlc_forge.services import sshremote

        return await sshremote.run(
            runner, workspace, project, env, sshremote.compose_words(project, env, *args), timeout=timeout
        )
    return await runner.run(
        [*_compose_args(workspace, project, env_name), *args],
        cwd=workspace.project_dir(project.slug),
        timeout=timeout,
        confirmed=confirmed,
    )


async def ps(runner: Runner, workspace: Workspace, project: Project, env_name: str) -> list[dict[str, Any]]:
    res = await compose(runner, workspace, project, env_name, "ps", "--all", "--format", "json", timeout=60)
    if not res.ok:
        return []
    text = res.stdout.strip()
    if not text:
        return []
    items = (
        json.loads(text) if text.startswith("[") else [json.loads(line) for line in text.splitlines() if line]
    )
    return [
        {
            "service": i.get("Service"),
            "state": i.get("State"),
            "health": i.get("Health") or None,
            "exit_code": i.get("ExitCode"),
            "image": i.get("Image"),
            "status": i.get("Status"),
        }
        for i in items
    ]


async def wait_healthy(
    runner: Runner, workspace: Workspace, project: Project, env_name: str, timeout: float = 180
) -> dict[str, Any]:
    """Wait until long-running services are running and healthy and one-off jobs exited 0."""
    deadline = time.monotonic() + timeout
    last: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        last = await ps(runner, workspace, project, env_name)
        jobs = [x for x in last if x["service"] == "migrate"]
        services = [x for x in last if x["service"] != "migrate"]
        failed_job = [j for j in jobs if j["state"] == "exited" and j["exit_code"] not in (0, None)]
        dead = [x for x in services if x["state"] in ("exited", "dead", "restarting")]
        if failed_job or dead:
            return {
                "healthy": False,
                "services": last,
                "reason": "migration job failed" if failed_job else f"{dead[0]['service']} stopped",
            }
        if (
            services
            and all(x["state"] == "running" and x["health"] in (None, "", "healthy") for x in services)
            and all(j["state"] == "exited" for j in jobs)
        ):
            return {"healthy": True, "services": last}
        await asyncio.sleep(3)
    return {"healthy": False, "services": last, "reason": f"not healthy within {int(timeout)}s"}


async def logs(
    runner: Runner, workspace: Workspace, project: Project, env_name: str, service: str | None, lines: int
) -> list[str]:
    args = ["logs", "--no-color", "--tail", str(max(1, min(lines, 1000)))] + ([service] if service else [])
    res = await compose(runner, workspace, project, env_name, *args, timeout=60)
    out: list[str] = (res.stdout + res.stderr).splitlines()[-lines:]
    return out


async def up(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    *,
    image_tag: str | None = None,
) -> dict[str, Any]:
    rendered = render(s, vault, workspace, project, env_name, image_tag=image_tag)
    res = await compose(runner, workspace, project, env_name, "up", "-d", "--no-build", "--remove-orphans")
    if not res.ok:
        return {
            "ok": False,
            "step": "docker compose up",
            "output_tail": (res.stdout + res.stderr).strip().splitlines()[-20:],
            **rendered,
        }
    health = await wait_healthy(runner, workspace, project, env_name)
    return {"ok": health["healthy"], **rendered, **health}


async def down(
    workspace: Workspace, runner: Runner, project: Project, env_name: str, *, remove_volumes: bool
) -> dict[str, Any]:
    args = ["down", "--remove-orphans"] + (["--volumes"] if remove_volumes else [])
    res = await compose(runner, workspace, project, env_name, *args, timeout=300, confirmed=remove_volumes)
    return {
        "ok": res.ok,
        "env": env_name,
        "volumes_removed": remove_volumes,
        "output_tail": (res.stdout + res.stderr).strip().splitlines()[-10:],
    }


async def health(
    s: Session,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    services: list[dict[str, Any]] | None = None,
    list_services: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
) -> dict[str, Any]:
    """``list_services`` (a provider's status) lists the containers after the HTTP checks (default: compose
    ps)."""
    from sdlc_forge.services import testing as tst

    env = get_env(s, project, env_name)
    checks: dict[str, Any] = {}
    # HTTP first, then the containers: a request wakes a service scaled to zero (Knative min_scale 0), so
    # listing the pods first would catch it starting
    if env.url:
        for path in ("/healthz", "/readyz"):
            try:
                status, _, body = await asyncio.to_thread(tst._get, env.url.rstrip("/") + path, timeout=30)
                checks[path] = {"status": status, "body": body[:200].decode("utf-8", "replace")}
            except OSError as exc:
                checks[path] = {"error": str(exc)[:200]}
    if services is None:
        services = await list_services() if list_services else await ps(runner, workspace, project, env_name)
    healthy = (
        bool(services)
        and all(
            x["state"] == "running" and x["health"] in (None, "", "healthy")
            for x in services
            if x["service"] != "migrate"
        )
        and all(c.get("status") == 200 for c in checks.values())
    )
    return {"env": env_name, "url": env.url, "healthy": healthy, "services": services, "http": checks}
