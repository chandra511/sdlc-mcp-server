"""Deployments with the Docker Compose provider: build once, deploy, health + smoke check, automatic rollback,
promotion of the same images, PostgreSQL backups and restores."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Build, Deployment, Environment, Project
from sdlc_forge.services import containers
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import to_dict
from sdlc_forge.services.projects import ensure_ignored


def dep_dict(d: Deployment) -> dict[str, Any]:
    out = to_dict(d)
    out.pop("environment_id", None)
    return out


def _latest(s: Session, env: Environment, status: str | None = "healthy") -> Deployment | None:
    stmt = select(Deployment).where(Deployment.environment_id == env.id)
    if status:
        stmt = stmt.where(Deployment.status == status)
    return s.scalar(stmt.order_by(Deployment.created_at.desc()).limit(1))


async def _image_id(runner: Runner, workspace: Workspace, project: Project, image: str) -> str | None:
    res = await runner.run(
        ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
        cwd=workspace.project_dir(project.slug),
        timeout=60,
    )
    return res.stdout.strip() if res.ok and res.stdout.strip() else None


async def ensure_images(
    s: Session,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    version: str,
    *,
    check_source: bool = True,
) -> dict[str, Any]:
    """Reuse the recorded build of each component for this version if its image still exists; else build."""
    images: dict[str, Any] = {}
    for comp in containers.surfaces(project):
        build = s.scalar(
            select(Build)
            .where(
                Build.project_id == project.id,
                Build.component == comp,
                Build.version == version,
                Build.status.in_(["built", "pushed"]),
            )
            .order_by(Build.created_at.desc())
            .limit(1)
        )
        image_id = await _image_id(runner, workspace, project, build.image) if build else None
        if (
            check_source
            and build is not None
            and image_id is not None
            and version == project.version
            and build.commit_sha
        ):
            # Build once per version: if this version's source changed since its images were built, reusing
            # them would deploy stale code, and rebuilding under the same tag would change what an
            # environment already running this version restarts into. Ask for a new version instead.
            root = workspace.project_dir(project.slug)
            built = await containers.source_tree(runner, root, build.commit_sha, comp)
            head = await containers.source_tree(runner, root, "HEAD", comp)
            if built and head and built != head:
                raise SDLCError(
                    f"{comp} changed since {version} was built (commit {build.commit_sha[:8]}); bump the "
                    "version (version_bump), commit, then deploy the new version"
                )
        if build is None or image_id is None or (build.image_id and image_id != build.image_id):
            res = await containers.image_build(
                s, workspace, runner, project, component=comp, version=version, registry="local"
            )
            if not res["ok"]:
                raise SDLCError(
                    f"building {comp} {version} failed: " + " | ".join(res.get("output_tail", [])[-5:])
                )
            images[comp] = {
                "image": res["image"],
                "image_id": res["image_id"],
                "build_id": res["id"],
                "built": True,
            }
        else:
            images[comp] = {"image": build.image, "image_id": image_id, "build_id": build.id, "built": False}
    return images


def _step(dep: Deployment, name: str, ok: bool, **detail: Any) -> None:
    dep.steps = [
        *dep.steps,
        {"step": name, "ok": ok, "at": datetime.now(UTC).isoformat(timespec="seconds"), **detail},
    ]


async def _start(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    version: str,
) -> dict[str, Any]:
    envs.render(s, vault, workspace, project, env.name, image_tag=version)
    res = await envs.compose(
        runner, workspace, project, env.name, "up", "-d", "--no-build", "--remove-orphans"
    )
    if not res.ok:
        return {
            "healthy": False,
            "reason": "docker compose up failed",
            "output_tail": (res.stdout + res.stderr).strip().splitlines()[-15:],
        }
    return await envs.wait_healthy(runner, workspace, project, env.name)


async def deploy(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    *,
    env_name: str,
    version: str | None,
    promoted_from: str | None = None,
    expected_images: dict[str, str] | None = None,
) -> dict[str, Any]:
    from sdlc_forge.services import testing

    env = envs.get_env(s, project, env_name)
    if env.provider != "compose":
        raise SDLCError(f"{env_name} uses the {env.provider} provider; only compose deploys are implemented")
    envs.compose_files(workspace, project, env_name)
    await containers._docker_ready(runner, workspace.project_dir(project.slug))
    version = version or project.version
    strategy = (env.config or {}).get("deploy_strategy", "recreate")
    previous = _latest(s, env)
    dep = Deployment(
        project_id=project.id,
        environment_id=env.id,
        version=version,
        strategy="recreate",
        status="running",
        steps=[],
        promoted_from=promoted_from,
    )
    s.add(dep)
    s.flush()
    if strategy != "recreate":
        _step(
            dep,
            "strategy",
            True,
            note=f"{strategy} requested; the compose provider recreates containers "
            "(short downtime) and relies on automatic rollback",
        )
    # promotions deploy the exact image ids the source environment tested, whatever HEAD is now
    images = await ensure_images(s, workspace, runner, project, version, check_source=not expected_images)
    dep.images = images
    _step(
        dep,
        "images",
        True,
        images={k: v["image_id"] for k, v in images.items()},
        built=[k for k, v in images.items() if v["built"]],
    )
    if expected_images:
        mismatch = {
            k: (v, images.get(k, {}).get("image_id"))
            for k, v in expected_images.items()
            if images.get(k, {}).get("image_id") != v
        }
        if mismatch:
            dep.status = "failed"
            _step(dep, "promotion-check", False, mismatch=mismatch)
            s.flush()
            raise SDLCError(f"promotion aborted: images differ from the source environment: {mismatch}")
        _step(dep, "promotion-check", True, note="same image ids as the source environment")
    if previous is not None and (env.protected or previous.status == "healthy"):
        try:
            backup = await db_backup(s, vault, workspace, runner, project, env_name, start_db=True)
            dep.backup = backup["file"]
            _step(dep, "backup", True, file=backup["file"])
        except SDLCError as exc:
            _step(dep, "backup", False, error=str(exc))
            if env.protected:
                dep.status = "failed"
                s.flush()
                raise SDLCError(f"pre-deploy backup of {env_name} failed, deploy stopped: {exc}") from exc
    health = await _start(s, vault, workspace, runner, project, env, version)
    _step(dep, "start", health["healthy"], **{k: v for k, v in health.items() if k != "services"})
    smoke: dict[str, Any] = {"ok": False}
    if health["healthy"]:
        smoke = testing.smoke(s, workspace, procs, project, base_url=env.url)
        _step(dep, "smoke", smoke["ok"], failed=[c["check"] for c in smoke["checks"] if not c["ok"]])
    dep.health = {"services": health.get("services", []), "smoke_ok": smoke.get("ok")}
    if health["healthy"] and smoke["ok"]:
        dep.status = "healthy"
        dep.finished_at = datetime.now(UTC)
        for old in s.scalars(
            select(Deployment).where(
                Deployment.environment_id == env.id, Deployment.status == "healthy", Deployment.id != dep.id
            )
        ):
            old.status = "superseded"
        env.config = {**(env.config or {}), "image_tag": version}
        s.flush()
        return {"ok": True, "deployment": dep_dict(dep), "url": env.url}
    # ---- automatic rollback ----
    dep.status = "failed"
    dep.finished_at = datetime.now(UTC)
    reason = health.get("reason") or "smoke test failed"
    log_tail = await envs.logs(runner, workspace, project, env_name, None, 40)
    out: dict[str, Any] = {"ok": False, "deployment": dep_dict(dep), "reason": reason, "logs_tail": log_tail}
    joined = "\n".join(log_tail).lower()
    if "password authentication failed" in joined:
        out["hint"] = (
            "The database volume was initialised with a different POSTGRES_PASSWORD than the one stored "
            "now (the secret was regenerated or rotated). Restore the old secret, or, if the data can "
            "go, remove the volume with env_down remove_volumes=true."
        )
    elif "secret_key" in joined and "at least 32" in joined:
        out["hint"] = "SECRET_KEY is too short for a non-dev environment; use secret_generate."
    if previous is None:
        out["rollback"] = "nothing to roll back to (first deployment); the environment is left as it is"
        s.flush()
        return out
    back = await _start(s, vault, workspace, runner, project, env, previous.version)
    rb = Deployment(
        project_id=project.id,
        environment_id=env.id,
        version=previous.version,
        images=previous.images,
        strategy="recreate",
        status="failed",
        rollback_of=dep.id,
        steps=[{"step": "rollback", "ok": back["healthy"], "to_version": previous.version}],
        finished_at=datetime.now(UTC),
    )
    s.add(rb)
    s.flush()
    if back["healthy"]:
        # Verify the restored version the same way as a normal deploy.
        rb_smoke = testing.smoke(s, workspace, procs, project, base_url=env.url)
        rb.steps = [*rb.steps, {"step": "smoke", "ok": rb_smoke["ok"]}]
        back["healthy"] = rb_smoke["ok"]
    rb.status = "healthy" if back["healthy"] else "failed"
    if back["healthy"]:
        previous.status = "superseded"
        dep.status = "rolled_back"
        env.config = {**(env.config or {}), "image_tag": previous.version}
    s.flush()
    out["rollback"] = {
        "to_version": previous.version,
        "healthy": back["healthy"],
        "deployment_id": rb.id,
        "database": "not restored automatically; the pre-deploy backup is "
        f"{dep.backup or 'not available'} (db_restore_env if the schema changed)",
    }
    out["deployment"] = dep_dict(dep)
    return out


async def promote(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    *,
    from_env: str,
    to_env: str,
) -> dict[str, Any]:
    src = envs.get_env(s, project, from_env)
    dst = envs.get_env(s, project, to_env)
    if dst.promotion_order <= src.promotion_order:
        raise SDLCError(f"{to_env} does not come after {from_env} in the promotion order")
    current = _latest(s, src)
    if current is None:
        raise SDLCError(f"nothing healthy is deployed in {from_env} to promote")
    expected = {k: v["image_id"] for k, v in (current.images or {}).items()}
    return await deploy(
        s,
        vault,
        workspace,
        runner,
        procs,
        project,
        env_name=to_env,
        version=current.version,
        promoted_from=current.id,
        expected_images=expected,
    )


async def rollback(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    *,
    env_name: str,
    to_version: str | None,
) -> dict[str, Any]:
    env = envs.get_env(s, project, env_name)
    history = list(
        s.scalars(
            select(Deployment)
            .where(Deployment.environment_id == env.id)
            .order_by(Deployment.created_at.desc())
        )
    )
    current = next((d for d in history if d.status == "healthy"), None)
    candidates = [d for d in history if d.status in ("superseded", "healthy") and d is not current]
    target = next((d for d in candidates if to_version in (None, d.version)), None)
    if target is None:
        raise SDLCError(
            "no earlier healthy deployment to roll back to"
            if not to_version
            else f"{to_version} was never healthy in {env_name}"
        )
    out = await deploy(s, vault, workspace, runner, procs, project, env_name=env_name, version=target.version)
    out["rolled_back_from"] = current.version if current else None
    return out


def history(s: Session, project: Project, env_name: str, limit: int) -> list[dict[str, Any]]:
    env = envs.get_env(s, project, env_name)
    rows = s.scalars(
        select(Deployment)
        .where(Deployment.environment_id == env.id)
        .order_by(Deployment.created_at.desc())
        .limit(max(1, min(limit, 100)))
    )
    return [dep_dict(d) for d in rows]


# ---- PostgreSQL backups of a compose environment ---------------------------------------------------------


async def db_backup(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    *,
    start_db: bool = False,
) -> dict[str, Any]:
    envs.render(s, vault, workspace, project, env_name)
    user = containers.db_name(project)
    db_running = any(
        x["service"] == "db" and x["state"] == "running"
        for x in await envs.ps(runner, workspace, project, env_name)
    )
    started_db = False
    if not db_running:
        if not start_db:
            raise SDLCError(f"the {env_name} database is not running; start the environment first (env_up)")
        # Only the database: its volume outlives a stopped stack, so it can be backed up before deploying.
        up = await envs.compose(
            runner, workspace, project, env_name, "up", "-d", "--no-build", "--wait", "db", timeout=240
        )
        if not up.ok:
            raise SDLCError(
                f"could not start the {env_name} database: {(up.stderr or up.stdout).strip()[-300:]}"
            )
        started_db = True
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())  # UTC, like the scheduled backups
    inside = f"/tmp/sdlc-backup-{stamp}.dump"  # noqa: S108 - path inside the database container
    res = await envs.compose(
        runner,
        workspace,
        project,
        env_name,
        "exec",
        "-T",
        "db",
        "pg_dump",
        "-U",
        user,
        "-d",
        user,
        "-Fc",
        "-f",
        inside,
        timeout=900,
    )
    if not res.ok:
        raise SDLCError(f"pg_dump failed: {(res.stderr or res.stdout).strip()[-300:]}")
    dest = workspace.project_path(project.slug, f".sdlc/backups/{env_name}-{stamp}.dump")
    ensure_ignored(workspace.project_dir(project.slug))
    dest.parent.mkdir(parents=True, exist_ok=True)
    cp = await envs.compose(
        runner, workspace, project, env_name, "cp", f"db:{inside}", str(dest), timeout=300
    )
    await envs.compose(
        runner, workspace, project, env_name, "exec", "-T", "db", "rm", "-f", inside, timeout=60
    )
    if not cp.ok or not dest.is_file():
        raise SDLCError(f"copying the backup out failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
    return {
        "env": env_name,
        "file": workspace.relative(dest),
        "bytes": dest.stat().st_size,
        **({"started_db": True} if started_db else {}),
    }


async def db_restore(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    backup: str,
) -> dict[str, Any]:
    src = workspace.project_path(project.slug, f".sdlc/backups/{backup.rsplit('/', 1)[-1]}")
    if not src.is_file() or not src.name.startswith(f"{env_name}-") or src.suffix != ".dump":
        raise SDLCError(f"backup {backup!r} not found for {env_name} (see db_backup_list)")
    safety = await db_backup(s, vault, workspace, runner, project, env_name)
    user = containers.db_name(project)
    inside = "/tmp/sdlc-restore.dump"  # noqa: S108 - path inside the database container
    cp = await envs.compose(runner, workspace, project, env_name, "cp", str(src), f"db:{inside}", timeout=300)
    if not cp.ok:
        raise SDLCError(f"copying the backup in failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
    res = await envs.compose(
        runner,
        workspace,
        project,
        env_name,
        "exec",
        "-T",
        "db",
        "pg_restore",
        "-U",
        user,
        "-d",
        user,
        "--clean",
        "--if-exists",
        "--no-owner",
        inside,
        timeout=1800,
    )
    await envs.compose(
        runner, workspace, project, env_name, "exec", "-T", "db", "rm", "-f", inside, timeout=60
    )
    return {
        "ok": res.ok,
        "env": env_name,
        "restored_from": workspace.relative(src),
        "previous_saved_as": safety["file"],
        **({} if res.ok else {"error": res.stderr.strip()[-400:]}),
    }


def summary(d: dict[str, Any]) -> str:
    return json.dumps(d, default=str)[:200]
