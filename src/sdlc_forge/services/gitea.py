"""A small client for a self-hosted Gitea (https://gitea.com, MIT licence): repositories, issues, labels,
comments, pull requests and Actions secrets over its REST API (``/api/v1``).

Safety rules, mirroring the :class:`~sdlc_forge.core.runner.Runner` for CLIs:

* requests only go to the configured ``providers.gitea_url`` (paths are built here, never taken whole from
  input), with the token from ``providers.gitea_token_file`` (or ``SDLC_GITEA_TOKEN``);
* reads run freely; every write (POST/PATCH/PUT/DELETE) needs ``confirmed=True``, which tools pass only after
  the user approved the action through a confirm token;
* the token never appears in results, errors or logs.

The client uses the standard library in a worker thread, so it adds no dependency.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sdlc_forge.core.errors import SDLCError

_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


@dataclass(frozen=True)
class GiteaConfig:
    url: str = "http://localhost:3000"
    token_file: Path | None = None

    @property
    def base(self) -> str:
        return self.url.rstrip("/")

    @property
    def api_base(self) -> str:
        """Where API requests go: ``localhost`` is dialled as 127.0.0.1, because on Windows trying ::1 first
        (Gitea's published port is IPv4) adds about two seconds to every request."""
        parts = urllib.parse.urlsplit(self.base)
        if parts.hostname == "localhost":
            netloc = "127.0.0.1" + (f":{parts.port}" if parts.port else "")
            return urllib.parse.urlunsplit(parts._replace(netloc=netloc)).rstrip("/")
        return self.base

    @property
    def host(self) -> str:
        return urllib.parse.urlsplit(self.base).netloc

    def token(self) -> str:
        token = os.environ.get("SDLC_GITEA_TOKEN", "").strip()
        if not token and self.token_file is not None:
            try:
                token = self.token_file.expanduser().read_text(encoding="utf-8").strip()
            except OSError as e:
                raise SDLCError(f"cannot read the Gitea token file {self.token_file}: {e.strerror}") from e
        if not token:
            raise SDLCError(
                "no Gitea API token: run scripts/forge-setup.py and set [providers] gitea_token_file "
                '= "~/.sdlc-forge/gitea-token" in sdlc-forge.toml (or SDLC_GITEA_TOKEN)'
            )
        return token

    def registry_token(self) -> str | None:
        """A package-only token for the container registry (``registry-token`` next to the API token file,
        written by scripts/forge-setup.py), or SDLC_GITEA_REGISTRY_TOKEN. None when there is none."""
        token = os.environ.get("SDLC_GITEA_REGISTRY_TOKEN", "").strip()
        if not token and self.token_file is not None:
            path = self.token_file.expanduser().parent / "registry-token"
            if path.is_file():
                token = path.read_text(encoding="utf-8").strip()
        return token or None


#: Set from the settings when the app starts (``app.build``); tests replace it.
CONFIG = GiteaConfig()


def configure(url: str, token_file: Path | None) -> None:
    global CONFIG
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.query or parts.fragment:
        raise SDLCError(f"providers.gitea_url must be http(s)://host[:port] (got {url!r})")
    CONFIG = GiteaConfig(url=url, token_file=token_file)


def split_repo(target: str) -> tuple[str, str]:
    """``owner/name``, or a URL of the configured Gitea (``http://localhost:3000/owner/name(.git)``)."""
    t = target.strip()
    if "://" in t:
        if not t.rstrip("/").startswith(CONFIG.base + "/"):
            raise SDLCError(f"the repository must live on the configured Gitea ({CONFIG.base})")
        t = t.rstrip("/")[len(CONFIG.base) + 1 :]
    t = t.removesuffix(".git")
    parts = t.split("/")
    if len(parts) != 2 or not all(_NAME.match(p) and p not in (".", "..") for p in parts):
        raise SDLCError("give the Gitea repository as owner/name (or its URL on the configured Gitea)")
    return parts[0], parts[1]


def public_url(url: Any) -> Any:
    """Links as the user knows them: Gitea builds some from the request host (127.0.0.1)."""
    if isinstance(url, str) and CONFIG.api_base != CONFIG.base and url.startswith(CONFIG.api_base + "/"):
        return CONFIG.base + url[len(CONFIG.api_base) :]
    return url


def is_gitea_url(url: str) -> bool:
    """A git remote URL that points at the configured Gitea."""
    return url.startswith(CONFIG.base + "/")


def git_auth_env() -> dict[str, str]:
    """Environment for git so it authenticates to the configured Gitea with the token, without putting the
    token on the command line or in the repository's config (git >= 2.31 reads GIT_CONFIG_* variables)."""
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"http.{CONFIG.base}/.extraHeader",
        "GIT_CONFIG_VALUE_0": f"Authorization: token {CONFIG.token()}",
    }


class GiteaError(SDLCError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def _quote(*segments: str) -> str:
    return "/".join(urllib.parse.quote(s, safe="") for s in segments)


async def request(
    method: str,
    path: str,
    *,
    body: Any = None,
    params: dict[str, Any] | None = None,
    confirmed: bool = False,
    timeout: float = 30,
) -> Any:
    """One API call; ``path`` starts with ``/`` and is relative to ``/api/v1``."""
    method = method.upper()
    if method in WRITE_METHODS and not confirmed:
        raise SDLCError(f"Gitea {method} {path} changes data and needs the user's confirmation first")
    if not path.startswith("/") or ".." in path.split("?")[0].split("/"):
        raise SDLCError("invalid Gitea API path")
    url = f"{CONFIG.api_base}/api/v1{path}"
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"token {CONFIG.token()}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)  # noqa: S310 - fixed base

    def call() -> Any:
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed base
                raw = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            with contextlib.suppress(ValueError, AttributeError):
                detail = str(json.loads(detail).get("message") or detail)
            raise GiteaError(e.code, f"Gitea {method} {path}: HTTP {e.code} {detail}".strip()) from None
        except urllib.error.URLError as e:
            raise GiteaError(
                0, f"Gitea at {CONFIG.base} is not reachable ({e.reason}); start it: scripts/forge-setup.py"
            ) from None
        return json.loads(raw) if raw.strip() else None

    return await asyncio.to_thread(call)


async def paged(
    path: str, params: dict[str, Any] | None = None, *, limit: int = 50, cap: int = 2000
) -> list[Any]:
    out: list[Any] = []
    page = 1
    while len(out) < cap:
        chunk = await request("GET", path, params={**(params or {}), "limit": limit, "page": page})
        if not isinstance(chunk, list) or not chunk:
            break
        out += chunk
        if len(chunk) < limit:
            break
        page += 1
    return out


# ---- repositories and pull requests ------------------------------------------------------------------


async def whoami() -> dict[str, Any]:
    data = await request("GET", "/user")
    return {"login": data.get("login"), "admin": data.get("is_admin")}


async def repo(owner: str, name: str) -> dict[str, Any] | None:
    try:
        return dict(await request("GET", f"/repos/{_quote(owner, name)}"))
    except GiteaError as e:
        if e.status == 404:
            return None
        raise


async def repo_create(owner: str, name: str, *, private: bool, description: str) -> dict[str, Any]:
    me = await whoami()
    body = {"name": name, "private": private, "description": description, "default_branch": "main"}
    if owner == me["login"]:
        data = await request("POST", "/user/repos", body=body, confirmed=True)
    else:
        data = await request("POST", f"/orgs/{_quote(owner)}/repos", body=body, confirmed=True)
    return dict(data)


async def secret_set(owner: str, name: str, key: str, value: str) -> None:
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,99}", key):
        raise SDLCError("secret names are UPPER_SNAKE_CASE")
    await request(
        "PUT",
        f"/repos/{_quote(owner, name)}/actions/secrets/{_quote(key)}",
        body={"data": value},
        confirmed=True,
    )


async def pr_create(
    owner: str, name: str, *, head: str, base: str, title: str, body: str, draft: bool
) -> dict[str, Any]:
    data = await request(
        "POST",
        f"/repos/{_quote(owner, name)}/pulls",
        body={"head": head, "base": base, "title": ("WIP: " if draft else "") + title, "body": body},
        confirmed=True,
    )
    return {"number": data.get("number"), "url": data.get("html_url"), "title": data.get("title")}


async def pr_list(owner: str, name: str, *, head: str | None) -> list[dict[str, Any]]:
    data = await paged(f"/repos/{_quote(owner, name)}/pulls", {"state": "open"})
    out = []
    for pr in data:
        if head and (pr.get("head") or {}).get("ref") != head:
            continue
        out.append(
            {
                "number": pr.get("number"),
                "title": pr.get("title"),
                "state": pr.get("state"),
                "url": pr.get("html_url"),
                "head": (pr.get("head") or {}).get("ref"),
                "base": (pr.get("base") or {}).get("ref"),
                "mergeable": pr.get("mergeable"),
            }
        )
    return out


async def workflow_runs(owner: str, name: str, *, limit: int = 10) -> list[dict[str, Any]]:
    data = await request("GET", f"/repos/{_quote(owner, name)}/actions/runs", params={"limit": limit})
    runs = (data or {}).get("workflow_runs") or []
    return [
        {
            "id": r.get("id"),
            "title": r.get("display_title") or r.get("name"),
            "event": r.get("event"),
            "branch": r.get("head_branch"),
            "sha": (r.get("head_sha") or "")[:12],
            "status": r.get("status"),
            "conclusion": r.get("conclusion"),
            "url": r.get("html_url"),
        }
        for r in runs
    ]
