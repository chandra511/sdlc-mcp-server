"""SSH transport for the ``ssh-vm`` provider: run commands on a Docker host over SSH and copy files with scp.

Host keys are pinned per project in ``.sdlc/ssh/known_hosts`` (trusted on first use, then a changed key
fails the connection); the user's own ~/.ssh/config and known_hosts are never modified. Remote commands are
built from fixed words and ``shlex.quote``d values only."""

from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project

_HOST = re.compile(r"^(?:[A-Za-z0-9._-]{1,64}@)?(?:[A-Za-z0-9.-]{1,253}|\[[0-9A-Fa-f:]+\])$")
_REMOTE_DIR = re.compile(r"^[A-Za-z0-9._/-]{1,200}$")


def ssh_config(env: Environment) -> dict[str, Any]:
    cfg = dict((env.config or {}).get("ssh") or {})
    if not cfg.get("host"):
        raise SDLCError(f"{env.name} has no SSH host; run env_ssh_configure first")
    return cfg


def validate(host: str, port: int, identity_file: str | None, remote_dir: str | None) -> dict[str, Any]:
    if not _HOST.match(host) or host.startswith("-"):
        raise SDLCError("host is user@hostname or hostname (letters, digits, dots, dashes)")
    if not 1 <= port <= 65535:
        raise SDLCError("port is 1-65535")
    out: dict[str, Any] = {"host": host, "port": port}
    if identity_file:
        p = Path(identity_file).expanduser()
        if not p.is_file():
            raise SDLCError(f"identity file not found: {identity_file}")
        out["identity_file"] = str(p)
    if remote_dir:
        if not _REMOTE_DIR.match(remote_dir) or ".." in remote_dir.split("/") or remote_dir.startswith("-"):
            raise SDLCError(
                "remote_dir is a relative or absolute path of letters, digits, '.', '_', '-', '/'"
            )
        out["remote_dir"] = remote_dir
    return out


def remote_dir(project: Project, env: Environment) -> str:
    cfg = ssh_config(env)
    return str(cfg.get("remote_dir") or f"sdlc-forge/{project.slug}-{env.name}")


def _known_hosts(workspace: Workspace, project: Project) -> Path:
    path = workspace.project_path(project.slug, ".sdlc/ssh/known_hosts")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.touch()
    return path


def _options(workspace: Workspace, project: Project, cfg: dict[str, Any]) -> list[str]:
    opts = [
        "-o",
        "BatchMode=yes",  # never prompt: keys or an agent only
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={_known_hosts(workspace, project).as_posix()}",
        "-o",
        "ConnectTimeout=15",
        "-o",
        "ServerAliveInterval=15",
    ]
    if cfg.get("identity_file"):
        opts += ["-o", "IdentitiesOnly=yes", "-i", str(cfg["identity_file"])]
    return opts


async def run(
    runner: Runner,
    workspace: Workspace,
    project: Project,
    env: Environment,
    words: list[str],
    *,
    cd: bool = True,
    timeout: float = 900,
) -> Any:
    """Run ``words`` on the remote host (each word shell-quoted), in the environment's folder by default."""
    cfg = ssh_config(env)
    command = " ".join(shlex.quote(w) for w in words)
    if cd:
        command = f"cd {shlex.quote(remote_dir(project, env))} && {command}"
    argv = [
        "ssh",
        *_options(workspace, project, cfg),
        "-p",
        str(cfg.get("port", 22)),
        "--",
        cfg["host"],
        command,
    ]
    return await runner.run(argv, cwd=workspace.project_dir(project.slug), timeout=timeout)


async def put(
    runner: Runner, workspace: Workspace, project: Project, env: Environment, local_rel: str, remote_name: str
) -> Any:
    """Copy a project file (path relative to the project folder) into the environment's remote folder."""
    cfg = ssh_config(env)
    target = f"{cfg['host']}:{remote_dir(project, env)}/{remote_name}"
    argv = [
        "scp",
        *_options(workspace, project, cfg),
        "-q",
        "-P",
        str(cfg.get("port", 22)),
        "--",
        local_rel,
        target,
    ]
    return await runner.run(argv, cwd=workspace.project_dir(project.slug), timeout=1800)


async def get(
    runner: Runner, workspace: Workspace, project: Project, env: Environment, remote_name: str, local_rel: str
) -> Any:
    cfg = ssh_config(env)
    source = f"{cfg['host']}:{remote_dir(project, env)}/{remote_name}"
    argv = [
        "scp",
        *_options(workspace, project, cfg),
        "-q",
        "-P",
        str(cfg.get("port", 22)),
        "--",
        source,
        local_rel,
    ]
    return await runner.run(argv, cwd=workspace.project_dir(project.slug), timeout=1800)


def compose_words(project: Project, env: Environment, *args: str) -> list[str]:
    from sdlc_forge.services import bluegreen

    files = [bluegreen.FILE] if bluegreen.enabled(env) else ["compose.yaml", "-f", f"compose.{env.name}.yaml"]
    return [
        "docker",
        "compose",
        "-p",
        f"{project.slug}-{env.name}",
        "-f",
        *files,
        "--env-file",
        f"{env.name}.env",
        *args,
    ]


async def sync(runner: Runner, workspace: Workspace, project: Project, env: Environment) -> dict[str, Any]:
    """Create the remote folder and copy the compose files and the rendered env file (mode 600) to it."""
    mk = await run(
        runner, workspace, project, env, ["mkdir", "-p", remote_dir(project, env)], cd=False, timeout=60
    )
    if not mk.ok:
        raise SDLCError(
            f"cannot reach {ssh_config(env)['host']} over SSH: {(mk.stderr or mk.stdout).strip()[-300:]}"
        )
    from sdlc_forge.services import bluegreen

    copied = []
    files = [
        ("deploy/compose.yaml", "compose.yaml"),
        (f"deploy/compose.{env.name}.yaml", f"compose.{env.name}.yaml"),
        (f"deploy/env/{env.name}.env", f"{env.name}.env"),
    ]
    if bluegreen.enabled(env):
        files.append((f"deploy/{bluegreen.FILE}", bluegreen.FILE))
        files.append((f"deploy/{bluegreen.EDGE_FILE}", bluegreen.EDGE_FILE))
    for local, name in files:
        res = await put(runner, workspace, project, env, local, name)
        if not res.ok:
            raise SDLCError(
                f"copying {local} to the host failed: {(res.stderr or res.stdout).strip()[-300:]}"
            )
        copied.append(name)
    await run(runner, workspace, project, env, ["chmod", "600", f"{env.name}.env"], timeout=60)
    return {"remote_dir": remote_dir(project, env), "copied": copied}


# Image ids are not portable between engines (the containerd image store reports the manifest-index digest,
# the classic store the config digest), so identity is checked on the layer digests plus creation time.
_FINGERPRINT = "{{json .RootFS.Layers}} {{.Created}}"


def _fingerprint(text: str) -> str | None:
    import hashlib

    text = text.strip()
    return hashlib.sha256(text.encode()).hexdigest()[:32] if text.startswith("[") else None


async def local_fingerprint(runner: Runner, workspace: Workspace, project: Project, image: str) -> str | None:
    res = await runner.run(
        ["docker", "image", "inspect", "--format", _FINGERPRINT, image],
        cwd=workspace.project_dir(project.slug),
        timeout=60,
    )
    return _fingerprint(res.stdout) if res.ok else None


async def remote_fingerprint(
    runner: Runner, workspace: Workspace, project: Project, env: Environment, image: str
) -> str | None:
    res = await run(
        runner,
        workspace,
        project,
        env,
        ["docker", "image", "inspect", "--format", _FINGERPRINT, image],
        cd=False,
        timeout=60,
    )
    return _fingerprint(res.stdout) if res.ok else None


async def ship_images(
    runner: Runner, workspace: Workspace, project: Project, env: Environment, images: dict[str, Any]
) -> dict[str, Any]:
    """Make the host hold exactly these image ids: skip what it has, else docker save -> scp -> load."""
    out: dict[str, Any] = {}
    await run(
        runner, workspace, project, env, ["mkdir", "-p", remote_dir(project, env)], cd=False, timeout=60
    )
    for comp, info in images.items():
        image = info["image"]
        want = await local_fingerprint(runner, workspace, project, image)
        if want is None:
            raise SDLCError(f"cannot inspect {image} on this machine")
        if await remote_fingerprint(runner, workspace, project, env, image) == want:
            out[comp] = "already on host (same layers)"
            continue
        tar_rel = f".sdlc/ship/{comp}-{want[:12]}.tar"
        tar = workspace.project_path(project.slug, tar_rel)
        tar.parent.mkdir(parents=True, exist_ok=True)
        saved = await runner.run(["docker", "save", "-o", str(tar), image], cwd=tar.parent, timeout=1800)
        if not saved.ok:
            raise SDLCError(f"docker save {image} failed: {(saved.stderr or saved.stdout).strip()[-300:]}")
        try:
            sent = await put(runner, workspace, project, env, tar_rel, tar.name)
            if not sent.ok:
                raise SDLCError(
                    f"copying {image} to the host failed: {(sent.stderr or sent.stdout).strip()[-300:]}"
                )
            loaded = await run(
                runner, workspace, project, env, ["docker", "load", "-i", tar.name], timeout=1800
            )
            await run(runner, workspace, project, env, ["rm", "-f", tar.name], timeout=60)
            if not loaded.ok:
                raise SDLCError(
                    f"docker load on the host failed: {(loaded.stderr or loaded.stdout).strip()[-300:]}"
                )
        finally:
            tar.unlink(missing_ok=True)
        if await remote_fingerprint(runner, workspace, project, env, image) != want:
            raise SDLCError(f"{image} on the host does not match the image built here (layers differ)")
        out[comp] = "shipped (docker save, scp, docker load; layers verified)"
    return out
