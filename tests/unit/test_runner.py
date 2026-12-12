from __future__ import annotations

import contextlib
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from sdlc_forge.config import RunnerSettings
from sdlc_forge.core.errors import CommandNotAllowedError, PolicyError
from sdlc_forge.core.redact import Redactor
from sdlc_forge.core.runner import Runner, executable_key
from sdlc_forge.core.workspace import Workspace


def test_executable_key() -> None:
    assert executable_key("npm.cmd") == "npm"
    assert executable_key("C:\\x\\Docker.EXE") == "docker"
    assert executable_key("git") == "git"


@pytest.mark.parametrize(
    "argv", [["bash", "-c", "echo"], ["powershell", "ls"], ["cmd", "/c", "dir"], ["rm", "-rf"]]
)
def test_not_allowlisted(runner: Runner, argv: list[str]) -> None:
    with pytest.raises(CommandNotAllowedError):
        runner.check(argv)


def test_path_in_executable_rejected(runner: Runner) -> None:
    with pytest.raises(PolicyError):
        runner.check([sys.executable, "--version"])


@pytest.mark.parametrize(
    "argv",
    [
        ["python", "-c", "print(1)"],
        ["git", "-c", "core.sshCommand=evil", "fetch"],
        ["git", "-C", "..", "status"],
        ["git", "--git-dir=../x", "status"],
        ["git", "config", "--global", "user.name", "x"],
        ["docker", "run", "--privileged", "alpine"],
    ],
)
def test_denied(runner: Runner, argv: list[str]) -> None:
    if runner.which(argv[0]) is None:
        pytest.skip(f"{argv[0]} not installed")
    with pytest.raises(PolicyError):
        runner.check(argv)


@pytest.mark.parametrize(
    ("argv", "needs"),
    [
        (["git", "status"], False),
        (["git", "push", "origin", "main"], True),
        (["git", "--namespace", "x", "push"], True),
        (["git", "commit", "-m", "push"], False),
        (["docker", "system", "prune", "-f"], True),
        (["docker", "--context", "prod", "push", "img"], True),
        (["docker", "build", "."], False),
        (["kubectl", "-n", "prod", "apply", "-f", "x.yaml"], True),
        (["kubectl", "get", "pods"], False),
    ],
)
def test_confirmation_rules(runner: Runner, argv: list[str], needs: bool) -> None:
    if runner.which(argv[0]) is None:
        pytest.skip(f"{argv[0]} not installed")
    _, needs_confirm = runner.check(argv)
    assert needs_confirm is needs


def _script(workspace: Workspace, name: str, body: str) -> Path:
    p = workspace.resolve(f"scripts/{name}")
    workspace.write_text(p, body)
    return p


async def test_run_ok_and_env_scrubbed(
    runner: Runner, workspace: Workspace, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SDLC_TEST_SECRET_VALUE", "should-not-leak")
    _script(workspace, "env.py", "import os\nprint('leaked:', os.environ.get('SDLC_TEST_SECRET_VALUE'))\n")
    res = await runner.run(["python", "env.py"], cwd=workspace.resolve("scripts"), env={"EXTRA": "1"})
    assert res.ok, res.stderr
    assert "leaked: None" in res.stdout
    assert res.log_path and Path(res.log_path).is_file()


async def test_cwd_must_be_inside_workspace(runner: Runner, tmp_path: Path) -> None:
    with pytest.raises(Exception, match="escapes the workspace"):
        await runner.run(["python", "--version"], cwd=tmp_path)


async def test_confirm_required_command_refused_without_confirmation(
    runner: Runner, workspace: Workspace
) -> None:
    if runner.which("git") is None:
        pytest.skip("git not installed")
    with pytest.raises(PolicyError, match="confirmation"):
        await runner.run(["git", "push"], cwd=workspace.root)


async def test_output_is_capped_and_redacted(workspace: Workspace, settings) -> None:
    redactor = Redactor()
    r = Runner(workspace, RunnerSettings(max_output_bytes=1000), redactor, settings.logs_dir)
    _script(
        workspace,
        "noisy.py",
        "print('token=ghp_' + 'a'*36)\nprint('password=hunter22')\nprint('x'*5000)\n",
    )
    res = await r.run(["python", "noisy.py"], cwd=workspace.resolve("scripts"))
    assert res.ok
    assert res.truncated
    assert "ghp_" not in res.stdout and "hunter22" not in res.stdout
    log_text = Path(res.log_path or "").read_text(encoding="utf-8")
    assert "hunter22" not in log_text


def _pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # A killed orphan stays a zombie until something reaps it, and in a container PID 1 often never does.
    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        with contextlib.suppress(OSError):
            return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
    return True


async def test_timeout_kills_process_tree(runner: Runner, workspace: Workspace) -> None:
    _script(
        workspace,
        "tree.py",
        "import subprocess, sys, time, pathlib\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
        "pathlib.Path('child.pid').write_text(str(child.pid))\n"
        "print('started', flush=True)\n"
        "time.sleep(120)\n",
    )
    start = time.monotonic()
    res = await runner.run(["python", "tree.py"], cwd=workspace.resolve("scripts"), timeout=3)
    assert res.timed_out and not res.ok
    assert time.monotonic() - start < 30
    pid = int(workspace.resolve("scripts/child.pid").read_text())
    for _ in range(20):
        if not _pid_alive(pid):
            break
        time.sleep(0.25)
    assert not _pid_alive(pid), "grandchild process survived the timeout"


def test_dev_server_refuses_a_port_another_program_holds(
    runner: Runner, workspace: Workspace, settings
) -> None:
    """A foreign server on the port would answer the health check and be reported as ours."""
    import socket

    from sdlc_forge.core.errors import SDLCError
    from sdlc_forge.core.processes import ProcessManager, port_in_use

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        assert port_in_use(url)
        procs = ProcessManager(runner, settings.logs_dir)
        with pytest.raises(SDLCError, match="already in use"):
            procs.start("x:backend", [sys.executable, "-c", "pass"], cwd=workspace.root, url=url)
        assert not procs.procs
    assert not port_in_use(url)
    assert not port_in_use("http://127.0.0.1")
