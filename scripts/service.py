"""Run SDLC Forge as a live local service (Windows): HTTP transport with a bearer token, started at logon and
restarted if it stops, next to the local forge (Gitea + Actions runner, scripts/forge-setup.py).

    python scripts/service.py install     # config + token + scheduled task, then start it
    python scripts/service.py status      # task state, endpoint check, tool count
    python scripts/service.py start | stop | restart
    python scripts/service.py uninstall   # remove the task (keeps config, token, workspace and logs)
    python scripts/service.py mcp-json DIR   # write DIR/.mcp.json so local MCP clients connect to the service

Files (outside the repository), in ``~/.sdlc-forge/``:

* ``sdlc-forge.toml``  service config: workspace, HTTP transport, Gitea providers
* ``http-token``       the bearer token clients send (``Authorization: Bearer ...``)
* ``logs/service.log`` server log (rotated)

The workspace (projects, state database, vault) is ``~/sdlc-forge-workspace`` unless the config says so.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HOME = Path.home() / ".sdlc-forge"
CONFIG = HOME / "sdlc-forge.toml"
TOKEN = HOME / "http-token"
LOG = HOME / "logs" / "service.log"
TASK = "SDLC Forge"
HOST, PORT = "127.0.0.1", 8765
ENDPOINT = f"http://{HOST}:{PORT}/mcp"


def _toml_path(p: Path) -> str:
    return p.as_posix()


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def ensure_files() -> None:
    if not TOKEN.exists():
        write_private(TOKEN, secrets.token_urlsafe(32) + "\n")
        print(f"created {TOKEN}")
    if not CONFIG.exists():
        workspace = Path.home() / "sdlc-forge-workspace"
        gitea_token = HOME / "gitea-token"
        text = f"""# SDLC Forge service configuration (scripts/service.py). Restart the service after editing.
workspace_root = "{_toml_path(workspace)}"
transport = "streamable-http"
http_host = "{HOST}"
http_port = {PORT}
http_token_file = "{_toml_path(TOKEN)}"
log_level = "INFO"
toolsets = ["core", "project", "requirements", "planning", "architecture", "backend", "frontend", "database",
            "quality", "testing", "security", "vcs", "cicd", "containers", "environments", "deploy",
            "release", "ops", "docs", "handover", "governance", "tracker"]

[providers]
vcs_host = "gitea"
tracker = "gitea"
gitea_url = "http://localhost:3000"
gitea_token_file = "{_toml_path(gitea_token)}"
"""
        write_private(CONFIG, text)
        print(f"created {CONFIG}")


def pythonw() -> Path:
    exe = ROOT / ".venv" / "Scripts" / "pythonw.exe"
    if not exe.is_file():
        raise SystemExit(
            f"{exe} not found: create the venv first (python -m venv .venv; pip install -e .[dev])"
        )
    return exe


def ps(script: str, *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],  # noqa: S607
        capture_output=True,
        text=True,
        check=check,
    )


def _q(s: str) -> str:
    return "'" + s.replace("'", "''") + "'"


def install() -> None:
    if sys.platform != "win32":
        raise SystemExit(
            "install uses the Windows Task Scheduler; on Linux use the systemd unit in docs/going-live.md"
        )
    ensure_files()
    args = f'-m sdlc_forge serve --config "{CONFIG}" --log-file "{LOG}"'
    script = f"""
$action = New-ScheduledTaskAction -Execute {_q(str(pythonw()))} -Argument {_q(args)} `
  -WorkingDirectory {_q(str(ROOT))}
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -StartWhenAvailable -AllowStartIfOnBatteries `
  -DontStopIfGoingOnBatteries `
  -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName {_q(TASK)} -Action $action -Trigger $trigger -Settings $settings `
  -Principal $principal -Description 'SDLC Forge MCP server (HTTP, localhost)' -Force | Out-Null
"""
    ps(script)
    print(f"registered scheduled task '{TASK}' (starts at logon, restarts on failure)")
    start()


def start() -> None:
    ps(f"Start-ScheduledTask -TaskName {_q(TASK)}")
    if wait_up():
        print(f"SDLC Forge is live: {ENDPOINT}")
    else:
        raise SystemExit(f"the service did not answer on {ENDPOINT}; see {LOG}")


def stop() -> None:
    ps(f"Stop-ScheduledTask -TaskName {_q(TASK)}", check=False)
    # the task stops pythonw; make sure nothing keeps the port
    for _ in range(20):
        if probe() is None:
            print("stopped")
            return
        time.sleep(0.5)
    print("stop requested; the port is still answering")


def uninstall() -> None:
    stop()
    ps(f"Unregister-ScheduledTask -TaskName {_q(TASK)} -Confirm:$false", check=False)
    print(f"removed the scheduled task (kept {HOME} and the workspace)")


def probe() -> int | None:
    """HTTP status of an unauthenticated request (401 means the service is up and guarded)."""
    try:
        with urllib.request.urlopen(ENDPOINT, timeout=3) as r:
            return int(r.status)
    except urllib.error.HTTPError as e:
        return int(e.code)
    except OSError:
        return None


def wait_up(timeout: float = 60) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if probe() == 401:
            return True
        time.sleep(1)
    return False


async def _tools() -> int:
    from mcp import Client
    from mcp.client.streamable_http import create_mcp_http_client, streamable_http_client

    headers = {"Authorization": f"Bearer {TOKEN.read_text().strip()}"}
    async with (
        create_mcp_http_client(headers=headers) as http,
        Client(streamable_http_client(ENDPOINT, http_client=http)) as c,
    ):
        return len((await c.list_tools()).tools)


def status() -> None:
    res = ps(f"(Get-ScheduledTask -TaskName {_q(TASK)}).State", check=False)
    print(f"task: {res.stdout.strip() or 'not installed'}")
    code = probe()
    print(f"endpoint {ENDPOINT}: " + ({None: "down", 401: "up (token required)"}.get(code, f"HTTP {code}")))
    if code == 401 and TOKEN.exists():
        try:
            print(f"tools available with the token: {asyncio.run(_tools())}")
        except Exception as e:
            print(f"authenticated check failed: {e}")
    print(f"config {CONFIG}\nlog    {LOG}")


def mcp_json(folder: Path) -> None:
    """A project-scoped .mcp.json: clients ask the user to approve it before connecting."""
    target = folder / ".mcp.json"
    data = json.loads(target.read_text(encoding="utf-8")) if target.exists() else {}
    data.setdefault("mcpServers", {})["sdlc-forge"] = {
        "type": "http",
        "url": ENDPOINT,
        "headers": {"Authorization": f"Bearer {TOKEN.read_text().strip()}"},
    }
    write_private(target, json.dumps(data, indent=2) + "\n")
    print(f"wrote {target} (the client asks you to approve 'sdlc-forge' the first time)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "command", choices=["install", "uninstall", "start", "stop", "restart", "status", "mcp-json"]
    )
    ap.add_argument("folder", nargs="?", type=Path, help="for mcp-json: the folder to write .mcp.json in")
    a = ap.parse_args()
    if a.command == "install":
        install()
    elif a.command == "uninstall":
        uninstall()
    elif a.command == "start":
        start()
    elif a.command == "stop":
        stop()
    elif a.command == "restart":
        stop()
        start()
    elif a.command == "status":
        status()
    else:
        if a.folder is None:
            raise SystemExit("give the folder: python scripts/service.py mcp-json D:/path/to/projects")
        mcp_json(a.folder)


if __name__ == "__main__":
    main()
