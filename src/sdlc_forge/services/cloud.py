"""Shared parts of the serverless-container providers (``knative``, ``aws-ecs``, ``azure-aca``,
``gcp-cloudrun``).

* **Credentials** come only from each cloud CLI's own login state (``aws configure sso`` / ``aws sso login``,
  ``az login``, ``gcloud auth login``). SDLC Forge never asks for, passes or stores them; the runner passes
  through only the variables that point at the CLIs' config folders.
* **Images** are built once on this machine and pushed to the cloud's registry (ECR, ACR, Artifact Registry)
  under ``<registry>/<project>-<component>:<version>``.
* **Spec files** (task definitions, Container Apps YAML, Cloud Run YAML) are written to ``.sdlc/tmp`` only for
  the one CLI call that reads them and deleted right after, because some carry secret values. Arguments never
  contain shell metacharacters: on Windows ``az`` and ``gcloud`` are ``.cmd`` files.
* **Database**: a managed PostgreSQL that you create (RDS, Azure Database for PostgreSQL flexible server,
  Cloud SQL). The environment points at it with ``db_host``; user, database name and password are the
  environment's usual ``POSTGRES_*`` values from the vault. Running PostgreSQL ourselves inside a serverless
  platform would mean data on ephemeral or network file storage, so it is deliberately not offered.
* **Backups** run as a one-off task/job in the app's own network (the database is usually private): a small
  helper container runs ``pg_dump``/``pg_restore`` and moves the dump through the configured object-storage
  bucket using the task's own identity (task role, managed identity, service account). This machine then
  downloads or uploads the file with the CLI and removes the object again."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import re
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.services import containers
from sdlc_forge.services import environments as envs
from sdlc_forge.services.providers import Provider

#: keys of the rendered env file that only make sense for Docker Compose
COMPOSE_ONLY = ("COMPOSE_PROJECT_NAME", "APP_NETWORK", "PUBLIC_BIND", "PUBLIC_PORT", "IMAGE_TAG", "REGISTRY")
_DNS = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
_HOST = re.compile(r"^(/cloudsql/[A-Za-z0-9:._-]{3,200}|[A-Za-z0-9]([A-Za-z0-9.-]{0,252}))$")
#: characters cmd.exe interprets; refused in every configured value that ends up on a command line
_UNSAFE = set("&|<>^%\"'!`$;()\r\n\t ")


def is_secret(key: str) -> bool:
    return (
        any(w in key for w in ("PASSWORD", "SECRET", "TOKEN", "CREDENTIAL", "PRIVATE", "API_KEY"))
        or key == "DATABASE_URL"
        or key.startswith("ALERT_")
    )


def plain_value(name: str, value: Any, *, required: bool = True, pattern: str | None = None) -> str:
    """A configuration value that is passed to a CLI: no whitespace or shell metacharacters."""
    if value is None or value == "":
        if required:
            raise SDLCError(f"{name} is required")
        return ""
    text = str(value)
    if len(text) > 300 or _UNSAFE & set(text) or text.startswith("-"):
        raise SDLCError(f"{name} contains characters that are not allowed")
    if pattern and not re.fullmatch(pattern, text):
        raise SDLCError(f"{name} {text!r} does not look right")
    return text


def db_host(value: str) -> str:
    if not _HOST.match(value or ""):
        raise SDLCError("db_host is the managed database's host name (or /cloudsql/PROJECT:REGION:INSTANCE)")
    return value


def dns_label(name: str, value: str, max_len: int = 63) -> str:
    if len(value) > max_len or not _DNS.match(value):
        raise SDLCError(f"{name} must be lower-case letters, digits and dashes (at most {max_len})")
    return value


def slugify(text: str, max_len: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:max_len].strip("-") or "x"


def config_hash(*parts: Any) -> str:
    """Short fingerprint of everything that should produce a new revision (image, settings, secrets)."""
    blob = json.dumps(parts, sort_keys=True, default=str).encode()
    return hashlib.sha256(blob).hexdigest()[:6]


def revision_suffix(version: str, fingerprint: str) -> str:
    return f"v{slugify(version, 30)}-{fingerprint}"


def components(project: Any) -> list[str]:
    return ["backend", "frontend"] if "frontend" in containers.surfaces(project) else ["backend"]


def frontend_proxy_conf(
    workspace: Any, project: Any, upstream: str, host: str, *, tls: bool = False
) -> str | None:
    """The project's own nginx.conf with the backend upstream replaced.

    The generated frontend proxies ``/api/``, ``/healthz`` and ``/readyz`` to ``http://backend:8000``, the
    Compose and Kubernetes service name. Serverless platforms route by host name instead, so the provider
    mounts a copy whose upstream is the platform's internal address and whose Host header names the backend.
    Returns None when the project has no frontend nginx.conf with that upstream."""
    path = workspace.project_path(project.slug, "frontend/nginx.conf")
    if not path.is_file():
        return None
    text: str = path.read_text(encoding="utf-8")
    if "http://backend:8000" not in text:
        return None
    text = re.sub(r"^\s*proxy_set_header\s+Host\s+\$host;\s*\n", "", text, flags=re.M)
    extra = f" proxy_set_header Host {host};"
    if tls:
        extra += " proxy_ssl_server_name on;"
    return text.replace("proxy_pass http://backend:8000;", f"proxy_pass {upstream};{extra}")


async def wait_http(url: str | None, timeout: float, path: str = "/healthz") -> bool:
    from sdlc_forge.services import testing as tst

    if not url:
        return False
    deadline = time.monotonic() + timeout
    while True:
        try:
            if tst._get(f"{url.rstrip('/')}{path}", timeout=5)[0] == 200:
                return True
        except OSError:
            pass
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(3)


def tail(res: Any, n: int = 15) -> list[str]:
    text: str = (res.stdout or "") + (res.stderr or "")
    return text.strip().splitlines()[-n:]


def err(res: Any) -> str:
    text: str = (res.stderr or res.stdout or "").strip()
    return text[-400:]


# ---- the backup helper ---------------------------------------------------------------------------------
# One script for all clouds; only the storage commands differ. It reads SDLC_OP (backup|restore) and
# SDLC_KEY (the object name) and the libpq variables PGHOST/PGPORT/PGUSER/PGDATABASE/PGSSLMODE/PGPASSWORD.

DBTOOL_SCRIPT = """set -eu
{setup}
f=/tmp/sdlc.dump
if [ "$SDLC_OP" = backup ]; then
  pg_dump -Fc -f "$f"
  {upload}
  echo "sdlc-dbtool: backup of $PGDATABASE written to $SDLC_KEY"
else
  {download}
  pg_restore --clean --if-exists --no-owner -d "$PGDATABASE" "$f"
  echo "sdlc-dbtool: $SDLC_KEY restored into $PGDATABASE"
fi
"""


def dbtool_script(setup: str, upload: str, download: str) -> str:
    return DBTOOL_SCRIPT.format(setup=setup, upload=upload, download=download)


class CloudProvider(Provider):
    """Base for the CLI-driven cloud providers: config, CLI calls, temp spec files, values and images."""

    cli = ""
    key = ""
    configure_tool = ""
    registry_host = ""

    @property
    def cfg(self) -> dict[str, Any]:
        cfg = dict((self.env.config or {}).get(self.key) or {})
        if not cfg:
            raise SDLCError(
                f"{self.env.name} is not configured for {self.name}; run {self.configure_tool} first"
            )
        return cfg

    @property
    def root(self) -> Path:
        return self.workspace.project_dir(self.project.slug)

    async def run(
        self,
        *args: str,
        timeout: float = 300,
        stdin: bytes | None = None,
        confirmed: bool = False,
        secret_output: bool = False,
    ) -> Any:
        return await self.runner.run(
            [self.cli, *args],
            cwd=self.root,
            timeout=timeout,
            stdin=stdin,
            confirmed=confirmed,
            secret_output=secret_output,
        )

    async def run_json(self, *args: str, what: str, **kw: Any) -> Any:
        res = await self.run(*args, **kw)
        if not res.ok:
            raise SDLCError(f"{what} failed: {err(res)}")
        try:
            return json.loads(res.stdout or "null")
        except json.JSONDecodeError as exc:
            raise SDLCError(f"{what}: {self.cli} did not return JSON: {res.stdout[:200]!r}") from exc

    @contextlib.contextmanager
    def spec_file(self, name: str, text: str) -> Iterator[str]:
        """A spec file for one CLI call, relative to the project folder; deleted afterwards (it may hold
        secret values)."""
        folder = self.workspace.project_path(self.project.slug, ".sdlc/tmp")
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{self.env.name}-{name}"
        path.write_text(text, encoding="utf-8")
        try:
            yield path.relative_to(self.root).as_posix()
        finally:
            path.unlink(missing_ok=True)

    def values(self, version: str) -> dict[str, str]:
        """The environment's settings and secrets (vault), with DATABASE_URL pointing at the managed
        database and the libpq variables the backup helper uses."""
        rendered = envs.render(
            self.s, self.vault, self.workspace, self.project, self.env.name, image_tag=version
        )
        path = self.root / rendered["file"].split("/", 1)[1]
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                values[k] = v
        path.unlink(missing_ok=True)  # the platform keeps its own copy
        for k in COMPOSE_ONLY:
            values.pop(k, None)
        cfg = self.cfg
        host, port, ssl = cfg["db_host"], str(cfg.get("db_port") or 5432), cfg.get("db_sslmode") or "require"
        user, db, pw = values["POSTGRES_USER"], values["POSTGRES_DB"], values["POSTGRES_PASSWORD"]
        if host.startswith("/cloudsql/"):
            values["DATABASE_URL"] = f"postgresql+psycopg://{user}:{pw}@/{db}?host={host}"
        else:
            values["DATABASE_URL"] = f"postgresql+psycopg://{user}:{pw}@{host}:{port}/{db}?sslmode={ssl}"
        values.update(
            PGHOST=host,
            PGPORT=port,
            PGUSER=user,
            PGDATABASE=db,
            PGSSLMODE="disable" if host.startswith("/cloudsql/") else ssl,
        )
        values["CORS_ORIGINS"] = json.dumps([self.env.url.rstrip("/")] if self.env.url else [])
        return values

    def plain(self, values: dict[str, str]) -> dict[str, str]:
        return {k: v for k, v in values.items() if not is_secret(k)}

    def secret(self, values: dict[str, str]) -> dict[str, str]:
        return {k: v for k, v in values.items() if is_secret(k)}

    def names(self) -> dict[str, str]:
        """Cloud resource name per component (and the helper jobs)."""
        base = f"{self.project.slug}-{self.env.name}"
        if len(base) > 22:
            base = f"{base[:15].rstrip('-')}-{config_hash(base)}"
        return {
            "backend": f"{base}-backend",
            "frontend": f"{base}-frontend",
            "migrate": f"{base}-migrate",
            "dbtool": f"{base}-dbtool",
            "base": base,
        }

    def image(self, component: str, version: str) -> str:
        return f"{self.registry_host}/{self.project.slug}-{component}:{version}"

    async def registry(self) -> str:
        """The registry host/path; log Docker in to it with the CLI's own credentials."""
        raise NotImplementedError

    async def ship(self, images: dict[str, Any]) -> dict[str, Any]:
        self.registry_host = await self.registry()
        out: dict[str, Any] = {}
        for comp, info in images.items():
            local = info["image"]
            version = local.rsplit(":", 1)[1]
            remote = self.image(comp, version)
            tagged = await self.runner.run(["docker", "tag", local, remote], cwd=self.root, timeout=60)
            if not tagged.ok:
                raise SDLCError(f"docker tag {local} failed: {err(tagged)}")
            pushed = await self.runner.run(
                ["docker", "push", remote], cwd=self.root, timeout=3600, confirmed=True
            )
            if not pushed.ok:
                raise SDLCError(f"pushing {remote} failed: {err(pushed)}")
            out[comp] = f"pushed {remote}"
        return out

    # -- backup / restore through the one-off helper ---------------------------------------------------------
    async def run_dbtool(self, op: str, key: str) -> dict[str, Any]:
        raise NotImplementedError

    async def download(self, key: str, dest: Path) -> Any:
        raise NotImplementedError

    async def upload(self, src: Path, key: str) -> Any:
        raise NotImplementedError

    async def delete_object(self, key: str) -> Any:
        raise NotImplementedError

    def _object_key(self, name: str) -> str:
        return f"sdlc-forge/{self.project.slug}/{name}"

    async def backup(self, *, start_db: bool = False) -> dict[str, Any]:
        # the managed database is always running; start_db has nothing to start
        if not self.cfg.get("backup_bucket"):
            raise SDLCError(f"{self.env.name} has no backup_bucket; set it with {self.configure_tool}")
        await self.check()
        _, dest = self._backup_path()
        key = self._object_key(dest.name)
        job = await self.run_dbtool("backup", key)
        if not job.get("ok"):
            raise SDLCError(f"the backup job failed: {job.get('error') or job}")
        got = await self.download(key, dest)
        await self.delete_object(key)
        if not got.ok or not dest.is_file():
            raise SDLCError(f"downloading the backup failed: {err(got)}")
        return {
            "env": self.env.name,
            "file": self.workspace.relative(dest),
            "bytes": dest.stat().st_size,
            "job": job.get("id"),
        }

    async def restore(self, src: Path) -> dict[str, Any]:
        if not self.cfg.get("backup_bucket"):
            raise SDLCError(f"{self.env.name} has no backup_bucket; set it with {self.configure_tool}")
        key = self._object_key(f"restore-{src.name}")
        sent = await self.upload(src, key)
        if not sent.ok:
            raise SDLCError(f"uploading the backup failed: {err(sent)}")
        try:
            job = await self.run_dbtool("restore", key)
        finally:
            await self.delete_object(key)
        return {
            "ok": bool(job.get("ok")),
            "job": job.get("id"),
            **({} if job.get("ok") else {"error": job.get("error")}),
        }
