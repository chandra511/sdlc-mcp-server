"""Deploy providers: one contract, several targets.

``deploy``/``promote``/``rollback`` (services/deploy.py) own the delivery policy: gates, build-once images,
promotion checks, pre-deploy backups, smoke tests and automatic rollback. A provider only knows how to talk to
its target:

======================  ===========================================================================
``check()``             the target is reachable and has what a deploy needs (raises otherwise)
``ship(images)``        make the target hold exactly these image ids
``up(version)``         start ``version`` and wait until it is healthy -> {"healthy", "reason", ...}
``status()``            services with state and health
``logs(service, n)``    recent log lines
``down(remove_volumes)``stop it (optionally deleting the database volume)
``backup(start_db)``    pg_dump into ``.sdlc/backups/<env>-<utc>.dump`` (local file)
``restore(path)``       pg_restore a local dump file
======================  ===========================================================================

``compose`` runs Docker Compose on this machine, ``ssh-vm`` runs the same compose files on a Docker host over
SSH, ``k8s`` applies Kubernetes manifests with kubectl, ``knative`` runs Knative Services (the engine behind
Cloud Run) on a Kubernetes cluster, and ``aws-ecs``, ``azure-aca`` and ``gcp-cloudrun`` drive ECS Fargate,
Azure Container Apps and Google Cloud Run through their official CLIs (see services/cloud.py)."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Environment, Project
from sdlc_forge.services import bluegreen, containers, sshremote
from sdlc_forge.services import environments as envs
from sdlc_forge.services.projects import ensure_ignored

PROVIDERS = ("compose", "ssh-vm", "k8s", "knative", "aws-ecs", "azure-aca", "gcp-cloudrun")


class Provider:
    name = "base"
    #: features beyond the contract: sidecar stacks (monitoring, scheduled backups) and in-network DAST
    features: frozenset[str] = frozenset()

    def __init__(
        self,
        s: Session,
        vault: Vault,
        workspace: Workspace,
        runner: Runner,
        project: Project,
        env: Environment,
    ) -> None:
        self.s, self.vault, self.workspace, self.runner = s, vault, workspace, runner
        self.project, self.env = project, env

    # -- contract -------------------------------------------------------------------------------------
    async def check(self) -> dict[str, Any]:
        raise NotImplementedError

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        raise NotImplementedError

    async def up(self, version: str) -> dict[str, Any]:
        raise NotImplementedError

    async def status(self) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def logs(self, service: str | None, lines: int) -> list[str]:
        raise NotImplementedError

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        raise NotImplementedError

    async def backup(self, *, start_db: bool = False) -> dict[str, Any]:
        raise NotImplementedError

    async def restore(self, src: Path) -> dict[str, Any]:
        raise NotImplementedError

    async def sql(self, query: str) -> list[list[str]]:
        """Rows of one statement run read-only in the environment's database (schema tools)."""
        raise SDLCError(
            f"reading the database is not available for the {self.name} provider ({self.env.name}); "
            "set config.database_url for the environment to read it directly"
        )

    # -- rollout strategies (optional) ------------------------------------------------------------------
    #: the deploy strategies this provider carries out; others fall back to the first one
    strategies: tuple[str, ...] = ("recreate",)

    def effective_strategy(self, requested: str) -> str:
        return requested if requested in self.strategies else self.strategies[0]

    async def finalize(self, version: str) -> dict[str, Any]:
        """After a healthy start and a passing smoke test: e.g. analyse and promote a canary."""
        return {"ok": True, "skipped": True}

    async def revert(self, version: str) -> dict[str, Any]:
        """Automatic rollback to ``version`` (the last healthy one) after a failed deploy."""
        return await self.up(version)

    # -- shared helpers -----------------------------------------------------------------------------------
    def _backup_path(self) -> tuple[str, Path]:
        """A new, unused file name: two dumps in the same second (e.g. restore's safety backup right after the
        backup being restored) must never overwrite each other."""
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())  # UTC, like the scheduled backups
        folder = self.workspace.project_path(self.project.slug, ".sdlc/backups")
        ensure_ignored(self.workspace.project_dir(self.project.slug))
        folder.mkdir(parents=True, exist_ok=True)
        dest, n = folder / f"{self.env.name}-{stamp}.dump", 1
        while dest.exists():
            n += 1
            dest = folder / f"{self.env.name}-{stamp}-{n}.dump"
        return f"{stamp}-{n}", dest


def psql_rows(output: str) -> list[list[str]]:
    """Rows of ``psql -XqtA -F <tab>`` output."""
    return [line.split("\t") for line in output.splitlines() if line.strip()]


READ_ONLY = "PGOPTIONS=-c default_transaction_read_only=on"


def require_feature(provider: Provider, feature: str, what: str) -> None:
    if feature not in provider.features:
        raise SDLCError(f"{what} is not available for the {provider.name} provider ({provider.env.name})")


class ComposeProvider(Provider):
    """Docker Compose on this machine."""

    name = "compose"
    features = frozenset({"sidecars", "dast"})
    strategies: tuple[str, ...] = ("recreate", "blue-green", "canary")

    async def compose(self, *args: str, timeout: float = 900, confirmed: bool = False) -> Any:
        return await envs.compose(
            self.runner,
            self.workspace,
            self.project,
            self.env.name,
            *args,
            timeout=timeout,
            confirmed=confirmed,
        )

    def _compose_files(self) -> None:
        if self.env.name in envs.COMPOSE_ENVS_EXCLUDED:
            raise SDLCError(
                "dev runs from backend/.env (backend_run / frontend_run); compose environments are e.g. "
                "staging and prod"
            )
        envs.compose_files(self.workspace, self.project, self.env.name)

    async def check(self) -> dict[str, Any]:
        self._compose_files()
        await containers._docker_ready(self.runner, self.workspace.project_dir(self.project.slug))
        return {"target": "local Docker"}

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        return {}  # built on this engine already

    async def _render(self, version: str | None) -> None:
        if bluegreen.enabled(self.env):
            bluegreen.generate(self.workspace, self.project)
        envs.render(self.s, self.vault, self.workspace, self.project, self.env.name, image_tag=version)

    async def up(self, version: str) -> dict[str, Any]:
        if bluegreen.is_canary(self.env):
            return await bluegreen.canary_up(self, version)
        if bluegreen.enabled(self.env):
            return await bluegreen.up(self, version)
        await self._render(version)
        res = await self.compose("up", "-d", "--no-build", "--remove-orphans")
        if not res.ok:
            out = {
                "healthy": False,
                "reason": "docker compose up failed",
                "output_tail": (res.stdout + res.stderr).strip().splitlines()[-15:],
            }
            failed = re.findall(r'service "([\w-]+)" didn\'t complete successfully', res.stdout + res.stderr)
            if failed:
                logs = await self.compose("logs", "--no-color", "--tail", "20", failed[-1])
                out["service_logs"] = {failed[-1]: (logs.stdout + logs.stderr).strip().splitlines()[-20:]}
            return out
        return await envs.wait_healthy(self.runner, self.workspace, self.project, self.env.name)

    async def finalize(self, version: str) -> dict[str, Any]:
        if bluegreen.is_canary(self.env):
            return await bluegreen.canary_finalize(self, version)
        return await super().finalize(version)

    async def revert(self, version: str) -> dict[str, Any]:
        if bluegreen.is_canary(self.env):
            return await bluegreen.canary_abort(self, version)
        return await super().revert(version)  # blue-green: switches back to the color still running it

    async def status(self) -> list[dict[str, Any]]:
        return await envs.ps(self.runner, self.workspace, self.project, self.env.name)

    async def logs(self, service: str | None, lines: int) -> list[str]:
        return await envs.logs(self.runner, self.workspace, self.project, self.env.name, service, lines)

    async def down(self, *, remove_volumes: bool) -> dict[str, Any]:
        return await envs.down(
            self.workspace, self.runner, self.project, self.env.name, remove_volumes=remove_volumes
        )

    # file transfer between this machine and the db container; ssh-vm overrides these two
    async def _copy_out(self, inside: str, dest: Path) -> Any:
        return await self.compose("cp", f"db:{inside}", str(dest), timeout=300)

    async def _copy_in(self, src: Path, inside: str) -> Any:
        return await self.compose("cp", str(src), f"db:{inside}", timeout=300)

    async def backup(self, *, start_db: bool = False) -> dict[str, Any]:
        await self._render(None)
        user = containers.db_name(self.project)
        db_running = any(x["service"] == "db" and x["state"] == "running" for x in await self.status())
        started_db = False
        if not db_running:
            if not start_db:
                raise SDLCError(
                    f"the {self.env.name} database is not running; start the environment first (env_up)"
                )
            # Only the database: its volume outlives a stopped stack, so it can be backed up before deploying.
            up = await self.compose("up", "-d", "--no-build", "--wait", "db", timeout=240)
            if not up.ok:
                raise SDLCError(
                    f"could not start the {self.env.name} database: {(up.stderr or up.stdout).strip()[-300:]}"
                )
            started_db = True
        stamp, dest = self._backup_path()
        inside = f"/tmp/sdlc-backup-{stamp}.dump"  # noqa: S108 - path inside the database container
        res = await self.compose("exec", "-T", "db", "pg_dump", "-U", user, "-d", user, "-Fc", "-f", inside)
        if not res.ok:
            raise SDLCError(f"pg_dump failed: {(res.stderr or res.stdout).strip()[-300:]}")
        cp = await self._copy_out(inside, dest)
        await self.compose("exec", "-T", "db", "rm", "-f", inside, timeout=60)
        if not cp.ok or not dest.is_file():
            raise SDLCError(f"copying the backup out failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
        return {
            "env": self.env.name,
            "file": self.workspace.relative(dest),
            "bytes": dest.stat().st_size,
            **({"started_db": True} if started_db else {}),
        }

    async def sql(self, query: str) -> list[list[str]]:
        await self._render(None)
        user = containers.db_name(self.project)
        res = await self.compose(
            "exec",
            "-T",
            "-e",
            READ_ONLY,
            "db",
            "psql",
            "-U",
            user,
            "-d",
            user,
            "-XqtA",
            "-F",
            "\t",
            "-c",
            query,
            timeout=120,
        )
        if not res.ok:
            raise SDLCError(
                f"reading the {self.env.name} database failed (is it running? env_up): "
                f"{(res.stderr or res.stdout).strip()[-300:]}"
            )
        return psql_rows(res.stdout)

    async def restore(self, src: Path) -> dict[str, Any]:
        user = containers.db_name(self.project)
        inside = "/tmp/sdlc-restore.dump"  # noqa: S108 - path inside the database container
        cp = await self._copy_in(src, inside)
        if not cp.ok:
            raise SDLCError(f"copying the backup in failed: {(cp.stderr or cp.stdout).strip()[-300:]}")
        res = await self.compose(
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
        await self.compose("exec", "-T", "db", "rm", "-f", inside, timeout=60)
        return {"ok": res.ok, **({} if res.ok else {"error": res.stderr.strip()[-400:]})}


class SshProvider(ComposeProvider):
    """The same compose files on a Docker host reached over SSH. Images travel as docker save/load (or are
    already there), the rendered env file is copied with mode 600, and every compose command runs remotely."""

    name = "ssh-vm"
    features = frozenset()

    async def check(self) -> dict[str, Any]:
        sshremote.ssh_config(self.env)  # configured at all? (most actionable error first)
        self._compose_files()
        if not self.env.url:
            raise SDLCError(
                f"{self.env.name} needs its public URL for health checks and smoke tests (env_create url=)"
            )
        return await self.check_connection()

    async def check_connection(self) -> dict[str, Any]:
        """SSH works and the host runs Docker (no compose files needed yet)."""
        res = await sshremote.run(
            self.runner,
            self.workspace,
            self.project,
            self.env,
            ["docker", "version", "--format", "{{.Server.Version}}"],
            cd=False,
            timeout=60,
        )
        if not res.ok:
            raise SDLCError(
                f"the Docker host {sshremote.ssh_config(self.env)['host']} is not usable over SSH: "
                f"{(res.stderr or res.stdout).strip()[-300:]}"
            )
        return {"target": sshremote.ssh_config(self.env)["host"], "docker": res.stdout.strip()}

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        return await sshremote.ship_images(self.runner, self.workspace, self.project, self.env, images)

    async def _render(self, version: str | None) -> None:
        await super()._render(version)
        await sshremote.sync(self.runner, self.workspace, self.project, self.env)

    async def _copy_out(self, inside: str, dest: Path) -> Any:
        name = f"transfer-{dest.name}"
        cp = await self.compose("cp", f"db:{inside}", name, timeout=300)
        if not cp.ok:
            return cp
        rel = self.workspace.project_path(self.project.slug, ".").resolve()
        got = await sshremote.get(
            self.runner,
            self.workspace,
            self.project,
            self.env,
            name,
            dest.resolve().relative_to(rel).as_posix(),
        )
        await sshremote.run(
            self.runner, self.workspace, self.project, self.env, ["rm", "-f", name], timeout=60
        )
        return got

    async def _copy_in(self, src: Path, inside: str) -> Any:
        name = f"transfer-{src.name}"
        rel = self.workspace.project_path(self.project.slug, ".").resolve()
        sent = await sshremote.put(
            self.runner,
            self.workspace,
            self.project,
            self.env,
            src.resolve().relative_to(rel).as_posix(),
            name,
        )
        if not sent.ok:
            return sent
        cp = await self.compose("cp", name, f"db:{inside}", timeout=300)
        await sshremote.run(
            self.runner, self.workspace, self.project, self.env, ["rm", "-f", name], timeout=60
        )
        return cp


def provider_class(name: str) -> type[Provider]:
    """The class behind a provider name (imported on first use: the cloud providers are large)."""
    if name == "compose":
        return ComposeProvider
    if name == "ssh-vm":
        return SshProvider
    if name == "k8s":
        from sdlc_forge.services.k8s import K8sProvider

        return K8sProvider
    if name == "knative":
        from sdlc_forge.services.knative import KnativeProvider

        return KnativeProvider
    if name == "aws-ecs":
        from sdlc_forge.services.aws_ecs import EcsProvider

        return EcsProvider
    if name == "azure-aca":
        from sdlc_forge.services.azure_aca import AcaProvider

        return AcaProvider
    if name == "gcp-cloudrun":
        from sdlc_forge.services.gcp_cloudrun import CloudRunProvider

        return CloudRunProvider
    raise SDLCError(f"unknown provider {name!r}; providers: {', '.join(PROVIDERS)}")


def get(
    s: Session, vault: Vault, workspace: Workspace, runner: Runner, project: Project, env: Environment
) -> Provider:
    return provider_class(env.provider)(s, vault, workspace, runner, project, env)
