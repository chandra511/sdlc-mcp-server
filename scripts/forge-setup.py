"""Set up the local forge (Gitea + Actions runner): SDLC Forge's git remote, tracker, CI and registry.

    python scripts/forge-setup.py            # create secrets, start the stack, create admin user and token
    python scripts/forge-setup.py --status   # show what is running

Secrets live outside the repository, in ``~/.sdlc-forge/``:

* ``forge.env``          compose variables (Gitea secret key, internal token, runner registration token)
* ``forge-admin.txt``    the admin login for the web UI (http://localhost:3000)
* ``gitea-token``        the API token SDLC Forge uses (``providers.gitea_token_file``)
* ``registry-token``     package-only token: ``docker login localhost:3000`` and the CI secret REGISTRY_TOKEN

Re-running is safe: existing secrets, users and tokens are kept.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import secrets
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "deploy" / "local" / "compose.yaml"
HOME = Path.home() / ".sdlc-forge"
ENV_FILE = HOME / "forge.env"
ADMIN_FILE = HOME / "forge-admin.txt"
TOKEN_FILE = HOME / "gitea-token"
REGISTRY_TOKEN_FILE = HOME / "registry-token"
ADMIN_USER = "forge-admin"
ADMIN_EMAIL = "forge-admin@forge.localhost"
URL = "http://localhost:3000"


def compose(*args: str, capture: bool = False) -> subprocess.CompletedProcess[str]:
    cmd = ["docker", "compose", "-f", str(COMPOSE), "--env-file", str(ENV_FILE), *args]
    return subprocess.run(cmd, check=True, text=True, capture_output=capture)


def gitea(*args: str) -> str:
    return compose("exec", "-T", "-u", "git", "gitea", "gitea", *args, capture=True).stdout.strip()


def write_private(path: Path, text: str) -> None:
    path.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def ensure_env() -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    if ENV_FILE.exists():
        return
    write_private(
        ENV_FILE,
        "\n".join(
            [
                f"FORGE_SECRET_KEY={secrets.token_hex(32)}",
                f"FORGE_INTERNAL_TOKEN={secrets.token_hex(32)}",
                f"FORGE_RUNNER_TOKEN={secrets.token_hex(20)}",
                "FORGE_HTTP_PORT=3000",
                "FORGE_SSH_PORT=2222",
                "",
            ]
        ),
    )
    print(f"created {ENV_FILE}")


def wait_healthy(timeout: float = 180) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"{URL}/api/healthz", timeout=5) as r:  # noqa: S310 - local URL
                if r.status == 200:
                    return
        except OSError:
            pass
        time.sleep(2)
    raise SystemExit("Gitea is not healthy; see: docker compose -f deploy/local/compose.yaml logs gitea")


def ensure_admin() -> None:
    users = gitea("admin", "user", "list", "--admin")
    if ADMIN_USER in users.split():
        return
    password = secrets.token_urlsafe(18)
    gitea(
        "admin",
        "user",
        "create",
        "--admin",
        "--username",
        ADMIN_USER,
        "--email",
        ADMIN_EMAIL,
        "--password",
        password,
        "--must-change-password=false",
    )
    write_private(ADMIN_FILE, f"url: http://localhost:3000\nuser: {ADMIN_USER}\npassword: {password}\n")
    print(f"created admin user {ADMIN_USER} (login in {ADMIN_FILE})")


def ensure_token() -> None:
    if TOKEN_FILE.exists():
        req = urllib.request.Request(  # noqa: S310 - local URL
            f"{URL}/api/v1/user", headers={"Authorization": f"token {TOKEN_FILE.read_text().strip()}"}
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - local URL
                if json.load(r).get("login") == ADMIN_USER:
                    return
        except OSError:
            pass
    name = f"sdlc-forge-{int(time.time())}"
    token = gitea(
        "admin",
        "user",
        "generate-access-token",
        "--username",
        ADMIN_USER,
        "--token-name",
        name,
        "--scopes",
        "all",
        "--raw",
    )
    write_private(TOKEN_FILE, token + "\n")
    print(f"created API token {name} ({TOKEN_FILE})")


def ensure_registry_login() -> None:
    if not REGISTRY_TOKEN_FILE.exists():
        name = f"registry-{int(time.time())}"
        token = gitea(
            "admin",
            "user",
            "generate-access-token",
            "--username",
            ADMIN_USER,
            "--token-name",
            name,
            "--scopes",
            "write:package",
            "--raw",
        )
        write_private(REGISTRY_TOKEN_FILE, token + "\n")
        print(f"created registry token {name} ({REGISTRY_TOKEN_FILE})")
    host = URL.split("://", 1)[1]
    subprocess.run(
        ["docker", "login", host, "-u", ADMIN_USER, "--password-stdin"],  # noqa: S607
        input=REGISTRY_TOKEN_FILE.read_text(encoding="utf-8").strip(),
        text=True,
        check=True,
        capture_output=True,
    )
    print(f"docker is logged in to the registry {host}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--status", action="store_true", help="show the stack and exit")
    args = ap.parse_args()
    ensure_env()
    if args.status:
        compose("ps")
        return
    compose("up", "-d", "--wait")
    wait_healthy()
    ensure_admin()
    ensure_token()
    ensure_registry_login()
    print("forge ready: http://localhost:3000 (runner registers itself)")
    print('SDLC Forge settings: [providers] vcs_host = "gitea", tracker = "gitea",')
    print(f'  gitea_url = "http://localhost:3000", gitea_token_file = "{TOKEN_FILE.as_posix()}"')


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as e:
        sys.stderr.write((e.stderr or "") + (e.stdout or ""))
        raise SystemExit(e.returncode) from e
