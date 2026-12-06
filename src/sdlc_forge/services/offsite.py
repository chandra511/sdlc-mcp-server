"""Off-site copies of database backups on any S3-compatible object store.

The default target is a managed MinIO server in one container on this machine (``sdlc-forge-minio``, data in
the ``sdlc-forge-minio-data`` volume, API on 127.0.0.1:19000, console on 127.0.0.1:19001). MinIO Inc. stopped
publishing community images in 2025, so the image is the community-maintained build of the same AGPL code
(``pgsty/minio``); ``server_image`` takes any MinIO-compatible image. Point ``endpoint`` at AWS S3, Backblaze
B2, Wasabi, Cloudflare R2, Garage, SeaweedFS or another MinIO to use that instead.

The client is rclone (MIT) in a throw-away container: no tool to install, and it speaks to every
S3-compatible service. Credentials live in the vault as the environment secrets ``OFFSITE_ACCESS_KEY`` and
``OFFSITE_SECRET_KEY`` and reach rclone as environment variables (never on a command line or on disk).

Layout: ``s3://<bucket>/<prefix>/<env>/<env>-<utc>.dump``. Every manual and pre-deploy backup is copied right
after it is taken; the scheduled-backup sidecar gets an rclone companion that copies new dumps every five
minutes. Retention deletes off-site dumps older than ``keep_days`` (applied after each copy, so it works on
services without lifecycle rules). ``dr_drill source="offsite"`` downloads a dump from the bucket and restores
it into a scratch database."""

from __future__ import annotations

import asyncio
import json
import re
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project
from sdlc_forge.services import environments as envs
from sdlc_forge.services.projects import ensure_ignored

RCLONE_IMAGE = "rclone/rclone:1.76.0"
MINIO_IMAGE = "pgsty/minio:RELEASE.2026-08-04T00-00-00Z"
MINIO_NAME = "sdlc-forge-minio"
MINIO_NETWORK = "sdlc-forge-offsite"
MINIO_VOLUME = "sdlc-forge-minio-data"
MINIO_PORTS = (19000, 19001)
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$")
_REGION = re.compile(r"^[a-z0-9-]{2,32}$")
_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{2,200}$")
_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "[::1]")


def config(env: Environment) -> dict[str, Any] | None:
    cfg = (env.config or {}).get("offsite")
    return dict(cfg) if cfg else None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _validate(endpoint: str | None, bucket: str, prefix: str, region: str, keep_days: int) -> None:
    if endpoint is not None:
        u = urllib.parse.urlsplit(endpoint)
        if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.query:
            raise SDLCError(
                "endpoint is an http(s) URL without credentials, e.g. https://s3.eu-west-1.amazonaws.com"
            )
    if not _BUCKET.match(bucket) or ".." in bucket:
        raise SDLCError("bucket names are 3-63 lower-case letters, digits, dots and dashes")
    if not _PREFIX.match(prefix) or ".." in prefix.split("/"):
        raise SDLCError("prefix is letters, digits, '.', '_', '-' and '/'")
    if not _REGION.match(region):
        raise SDLCError("region looks like us-east-1")
    if not 1 <= keep_days <= 3650:
        raise SDLCError("keep_days is 1-3650")


def container_endpoint(cfg: dict[str, Any]) -> str:
    """The endpoint as seen from a container: the managed server by name, this machine via
    host.docker.internal."""
    if cfg.get("managed"):
        return f"http://{MINIO_NAME}:9000"
    u = urllib.parse.urlsplit(str(cfg["endpoint"]))
    if u.hostname in _LOCAL_HOSTS:
        netloc = "host.docker.internal" + (f":{u.port}" if u.port else "")
        return str(urllib.parse.urlunsplit((u.scheme, netloc, u.path, "", "")))
    return str(cfg["endpoint"])


def rclone_env(cfg: dict[str, Any], access_key: str, secret_key: str) -> dict[str, str]:
    """rclone remote ``off:`` configured through environment variables."""
    endpoint = container_endpoint(cfg)
    return {
        "RCLONE_CONFIG_OFF_TYPE": "s3",
        "RCLONE_CONFIG_OFF_PROVIDER": "AWS" if "amazonaws.com" in endpoint else "Other",
        "RCLONE_CONFIG_OFF_ENDPOINT": endpoint,
        "RCLONE_CONFIG_OFF_REGION": cfg.get("region", "us-east-1"),
        "RCLONE_CONFIG_OFF_FORCE_PATH_STYLE": "true",
        "RCLONE_CONFIG_OFF_ACCESS_KEY_ID": access_key,
        "RCLONE_CONFIG_OFF_SECRET_ACCESS_KEY": secret_key,
    }


def remote_dir(cfg: dict[str, Any], env_name: str) -> str:
    return f"off:{cfg['bucket']}/{cfg['prefix'].strip('/')}/{env_name}"


def _creds(s: Session, vault: Vault, env: Environment) -> tuple[str, str]:
    have = {x.name: x for x in envs._secrets(s, env)}
    if "OFFSITE_ACCESS_KEY" not in have or "OFFSITE_SECRET_KEY" not in have:
        raise SDLCError(f"{env.name} has no off-site credentials; run offsite_configure")
    return (
        vault.decrypt(have["OFFSITE_ACCESS_KEY"].ciphertext),
        vault.decrypt(have["OFFSITE_SECRET_KEY"].ciphertext),
    )


def _backups_dir(workspace: Workspace, project: Project) -> Path:
    folder = workspace.project_path(project.slug, ".sdlc/backups")
    ensure_ignored(workspace.project_dir(project.slug))
    folder.mkdir(parents=True, exist_ok=True)
    return folder


async def rclone(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    *args: str,
    cfg: dict[str, Any] | None = None,
    timeout: float = 1800,
) -> Any:
    """Run rclone in a throw-away container with .sdlc/backups mounted at /backups."""
    cfg = cfg or config(env)
    if not cfg:
        raise SDLCError(f"{env.name} has no off-site target; run offsite_configure")
    key, secret = _creds(s, vault, env)
    renv = rclone_env(cfg, key, secret)
    argv = ["docker", "run", "--rm", "-v", f"{_backups_dir(workspace, project)}:/backups"]
    if cfg.get("managed"):
        argv += ["--network", MINIO_NETWORK]
    else:
        argv += ["--add-host", "host.docker.internal:host-gateway"]
    for name in renv:
        argv += ["-e", name]  # values travel in the environment of the docker CLI, not on its command line
    argv += [RCLONE_IMAGE, *args]
    return await runner.run(argv, cwd=workspace.project_dir(project.slug), timeout=timeout, env=renv)


# ---- the managed MinIO server -------------------------------------------------------------------------


def _minio_state(vault: Vault) -> Path:
    return vault.key_file.parent / "offsite-minio.json"


def minio_credentials(vault: Vault) -> tuple[str, str]:
    """Root credentials of the managed server: generated once, kept encrypted next to the vault key."""
    path = _minio_state(vault)
    if path.is_file():
        doc = json.loads(path.read_text(encoding="utf-8"))
        return vault.decrypt(doc["user"]), vault.decrypt(doc["password"])
    user, password = "forge" + vault.generate(11).lower(), vault.generate(40)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"user": vault.encrypt(user), "password": vault.encrypt(password)}), encoding="utf-8"
    )
    return user, password


async def ensure_minio(
    vault: Vault, workspace: Workspace, runner: Runner, project: Project, image: str = MINIO_IMAGE
) -> dict[str, Any]:
    cwd = workspace.project_dir(project.slug)
    user, password = minio_credentials(vault)
    state = await runner.run(
        ["docker", "inspect", "--format", "{{.State.Running}}", MINIO_NAME], cwd=cwd, timeout=30
    )
    if state.ok:  # the server exists: it must be ours (another data directory has other root credentials)
        env = await runner.run(
            ["docker", "inspect", "--format", "{{range .Config.Env}}{{println .}}{{end}}", MINIO_NAME],
            cwd=cwd,
            timeout=30,
        )
        if env.ok and f"MINIO_ROOT_USER={user}" not in env.stdout.splitlines():
            raise SDLCError(
                f"the Docker container {MINIO_NAME} was started by another SDLC Forge data directory and "
                "does not accept this one's credentials; use endpoint/access_key/secret_key with that "
                f"server's credentials, or remove it (docker rm -f {MINIO_NAME}; its objects stay in the "
                f"volume {MINIO_VOLUME}) and configure again"
            )
    if state.ok and state.stdout.strip() == "true":
        return {"server": MINIO_NAME, "started": False}
    await runner.run(["docker", "network", "create", MINIO_NETWORK], cwd=cwd, timeout=60)  # may exist
    if state.ok:  # exists but stopped
        res = await runner.run(["docker", "start", MINIO_NAME], cwd=cwd, timeout=60)
    else:
        res = await runner.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                MINIO_NAME,
                "--restart",
                "unless-stopped",
                "--label",
                "sdlc-forge.offsite=1",
                "--network",
                MINIO_NETWORK,
                "-p",
                f"127.0.0.1:{MINIO_PORTS[0]}:9000",
                "-p",
                f"127.0.0.1:{MINIO_PORTS[1]}:9001",
                "-v",
                f"{MINIO_VOLUME}:/data",
                "-e",
                "MINIO_ROOT_USER",
                "-e",
                "MINIO_ROOT_PASSWORD",
                image,
                "server",
                "/data",
                "--console-address",
                ":9001",
            ],
            cwd=cwd,
            timeout=600,
            env={"MINIO_ROOT_USER": user, "MINIO_ROOT_PASSWORD": password},
        )
    if not res.ok:
        raise SDLCError(f"starting the MinIO server failed: {(res.stderr or res.stdout).strip()[-300:]}")
    return {"server": MINIO_NAME, "started": True}


# ---- configure, copy, list, fetch -----------------------------------------------------------------------


async def configure(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    *,
    endpoint: str | None,
    bucket: str,
    access_key: str | None,
    secret_key: str | None,
    region: str,
    prefix: str | None,
    keep_days: int,
    server_image: str | None = None,
) -> dict[str, Any]:
    env = envs.get_env(s, project, env_name)
    prefix = prefix or project.slug
    _validate(endpoint, bucket, prefix, region, keep_days)
    managed = endpoint is None
    out: dict[str, Any] = {"env": env_name}
    if managed:
        if server_image and not _IMAGE.match(server_image):
            raise SDLCError("server_image is an image reference such as pgsty/minio:RELEASE...")
        out["minio"] = await ensure_minio(vault, workspace, runner, project, server_image or MINIO_IMAGE)
        access_key, secret_key = minio_credentials(vault)
        endpoint = f"http://127.0.0.1:{MINIO_PORTS[0]}"
        out["console"] = f"http://127.0.0.1:{MINIO_PORTS[1]}"
    elif not access_key or not secret_key:
        raise SDLCError("an external endpoint needs access_key and secret_key")
    assert access_key is not None and secret_key is not None
    envs.secret_put(s, vault, project, env_name, "OFFSITE_ACCESS_KEY", access_key, "offsite")
    envs.secret_put(s, vault, project, env_name, "OFFSITE_SECRET_KEY", secret_key, "offsite")
    cfg = {
        "endpoint": endpoint,
        "bucket": bucket,
        "prefix": prefix.strip("/"),
        "region": region,
        "keep_days": keep_days,
        "managed": managed,
        "configured_at": _now(),
    }
    env.config = {**(env.config or {}), "offsite": cfg}
    s.flush()
    # the bucket (rclone mkdir is idempotent); a fresh server needs a few seconds before it answers
    res: Any = None
    for _ in range(20):
        res = await rclone(s, vault, workspace, runner, project, env, "mkdir", f"off:{bucket}", timeout=120)
        if res.ok:
            break
        await asyncio.sleep(2)
    out.update(
        offsite=cfg,
        reachable=bool(res is not None and res.ok),
        **({} if res is not None and res.ok else {"error": (res.stderr or res.stdout).strip()[-400:]}),
        layout=f"s3://{bucket}/{cfg['prefix']}/{env_name}/<env>-<utc>.dump",
        secrets="OFFSITE_ACCESS_KEY and OFFSITE_SECRET_KEY are stored encrypted for this environment",
        next="every db_backup_env and pre-deploy backup is now copied off-site; backup_schedule adds a "
        "sidecar that copies scheduled dumps; dr_drill source='offsite' restores from the bucket",
    )
    return out


async def push(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    file_rel: str,
) -> dict[str, Any]:
    cfg = config(env)
    if not cfg:
        raise SDLCError(f"{env.name} has no off-site target; run offsite_configure")
    name = file_rel.rsplit("/", 1)[-1]
    target = f"{remote_dir(cfg, env.name)}/{name}"
    res = await rclone(s, vault, workspace, runner, project, env, "copyto", f"/backups/{name}", target)
    if not res.ok:
        return {"ok": False, "error": (res.stderr or res.stdout).strip()[-300:]}
    pruned = await prune(s, vault, workspace, runner, project, env)
    return {"ok": True, "object": target.replace("off:", "s3://", 1), "retention": pruned}


async def prune(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env: Environment
) -> dict[str, Any]:
    cfg = config(env)
    assert cfg is not None
    res = await rclone(
        s,
        vault,
        workspace,
        runner,
        project,
        env,
        "delete",
        remote_dir(cfg, env.name),
        "--min-age",
        f"{cfg['keep_days']}d",
        "--include",
        f"{env.name}-*.dump",
        "-v",
        timeout=600,
    )
    deleted = len(re.findall(r": Deleted", res.stderr or ""))
    return {"ok": res.ok, "keep_days": cfg["keep_days"], "deleted": deleted}


async def after_backup(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env: Environment,
    file_rel: str,
) -> dict[str, Any] | None:
    """Copy a fresh backup off-site when the environment has a target (never fails the caller)."""
    if not config(env):
        return None
    try:
        return await push(s, vault, workspace, runner, project, env, file_rel)
    except SDLCError as exc:
        return {"ok": False, "error": str(exc)}


async def listing(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env_name: str
) -> dict[str, Any]:
    env = envs.get_env(s, project, env_name)
    cfg = config(env)
    if not cfg:
        raise SDLCError(f"{env_name} has no off-site target; run offsite_configure")
    res = await rclone(
        s, vault, workspace, runner, project, env, "lsjson", remote_dir(cfg, env_name), "--files-only"
    )
    if not res.ok:
        raise SDLCError(f"listing the bucket failed: {(res.stderr or res.stdout).strip()[-300:]}")
    items = sorted(json.loads(res.stdout or "[]"), key=lambda x: x.get("ModTime", ""), reverse=True)
    return {
        "env": env_name,
        "location": remote_dir(cfg, env_name).replace("off:", "s3://", 1),
        "keep_days": cfg["keep_days"],
        "backups": [{"name": x["Name"], "bytes": x["Size"], "modified": x["ModTime"]} for x in items],
    }


async def fetch(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    project: Project,
    env_name: str,
    name: str | None,
) -> Path:
    """Download an off-site dump (default: the newest) into .sdlc/backups/offsite/ and return its path."""
    found = (await listing(s, vault, workspace, runner, project, env_name))["backups"]
    if name:
        found = [x for x in found if x["name"] == name.rsplit("/", 1)[-1]]
    found = [x for x in found if re.fullmatch(rf"{re.escape(env_name)}-[0-9A-Za-z_-]+\.dump", x["name"])]
    if not found:
        raise SDLCError(f"no {env_name} backup off-site{f' named {name}' if name else ''} (offsite_list)")
    env = envs.get_env(s, project, env_name)
    cfg = config(env)
    assert cfg is not None
    pick = found[0]["name"]
    dest: Path = _backups_dir(workspace, project) / "offsite" / str(pick)
    dest.parent.mkdir(parents=True, exist_ok=True)
    res = await rclone(
        s,
        vault,
        workspace,
        runner,
        project,
        env,
        "copyto",
        f"{remote_dir(cfg, env_name)}/{pick}",
        f"/backups/offsite/{pick}",
    )
    if not res.ok or not dest.is_file():
        raise SDLCError(f"downloading {pick} failed: {(res.stderr or res.stdout).strip()[-300:]}")
    return dest


def sidecar(env: Environment) -> dict[str, Any] | None:
    """The rclone companion of the scheduled-backup sidecar (compose service), or None without a target."""
    cfg = config(env)
    if not cfg:
        return None
    renv = rclone_env(cfg, "${OFFSITE_ACCESS_KEY:?run offsite_configure}", "${OFFSITE_SECRET_KEY:?}")
    target = remote_dir(cfg, env.name)
    script = (
        "while true; do "
        f'rclone copy /backups {target} --max-depth 1 --include "{env.name}-*.dump" && '
        f'rclone delete {target} --min-age {cfg["keep_days"]}d --include "{env.name}-*.dump"; '
        "sleep 300; done"
    )
    doc: dict[str, Any] = {
        "image": RCLONE_IMAGE,
        "entrypoint": ["sh", "-c", script],
        "environment": renv,
        "volumes": ["../.sdlc/backups:/backups:ro"],
        "restart": "unless-stopped",
        "security_opt": ["no-new-privileges:true"],
    }
    if cfg.get("managed"):
        doc["networks"] = ["offsite"]
    else:
        doc["extra_hosts"] = ["host.docker.internal:host-gateway"]
    return doc
