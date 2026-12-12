"""Long-running background processes (dev servers). Output goes to a log file; stopping kills the tree."""

from __future__ import annotations

import atexit
import contextlib
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.ids import new_ulid
from sdlc_forge.core.runner import Runner

IS_WINDOWS = sys.platform == "win32"


@dataclass
class ManagedProcess:
    id: str
    name: str
    argv: list[str]
    cwd: str
    log_path: str
    popen: subprocess.Popen[bytes]
    started_at: float = field(default_factory=time.time)
    url: str | None = None

    def info(self) -> dict[str, Any]:
        code = self.popen.poll()
        return {
            "id": self.id,
            "name": self.name,
            "pid": self.popen.pid,
            "running": code is None,
            "exit_code": code,
            "url": self.url,
            "log_path": self.log_path,
            "uptime_seconds": round(time.time() - self.started_at, 1),
        }


def port_in_use(url: str) -> bool:
    """True when something already accepts connections on the URL's host and port."""
    parts = urllib.parse.urlsplit(url)
    if not parts.hostname or not parts.port:
        return False
    with contextlib.suppress(OSError), socket.create_connection((parts.hostname, parts.port), timeout=0.5):
        return True
    return False


class ProcessManager:
    def __init__(self, runner: Runner, logs_dir: Path) -> None:
        self.runner = runner
        self.logs_dir = logs_dir
        self.procs: dict[str, ManagedProcess] = {}
        atexit.register(self.stop_all)

    def start(
        self,
        name: str,
        argv: list[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        url: str | None = None,
    ) -> ManagedProcess:
        for p in self.procs.values():
            if p.name == name and p.popen.poll() is None:
                raise SDLCError(f"{name!r} is already running (process {p.id}); stop it first")
        if url and port_in_use(url):
            # otherwise the health check would reach that other server and report it as ours
            raise SDLCError(
                f"{url} is already in use by a program this server did not start; stop it or use another port"
            )
        resolved, needs_confirm = self.runner.check(argv)
        if needs_confirm:
            raise SDLCError("this command needs confirmation and cannot run in the background")
        cwd = self.runner.workspace._inside(cwd, self.runner.workspace.root)
        pid = new_ulid()
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.logs_dir / f"proc-{pid}.log"
        log = log_path.open("wb")
        kwargs: dict[str, Any] = {}
        if IS_WINDOWS:
            kwargs["creationflags"] = 0x00000200 | 0x08000000
        else:
            kwargs["start_new_session"] = True
        popen = subprocess.Popen(
            [resolved, *argv[1:]],
            cwd=str(cwd),
            env=self.runner._env(env),
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            **kwargs,
        )
        log.close()
        proc = ManagedProcess(pid, name, list(argv), str(cwd), str(log_path), popen, url=url)
        self.procs[pid] = proc
        return proc

    def wait_http(self, proc: ManagedProcess, url: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if proc.popen.poll() is not None:
                return False
            try:
                with urllib.request.urlopen(url, timeout=2) as r:  # noqa: S310 - localhost dev server
                    if r.status < 500:
                        return True
            except (urllib.error.URLError, OSError, TimeoutError):
                pass
            time.sleep(0.5)
        return False

    def tail(self, proc_id: str, lines: int = 60) -> list[str]:
        proc = self.get(proc_id)
        text = Path(proc.log_path).read_text(encoding="utf-8", errors="replace")
        return [self.runner.redactor.text(line) for line in text.splitlines()[-lines:]]

    def get(self, proc_id: str) -> ManagedProcess:
        proc = self.procs.get(proc_id) or next((p for p in self.procs.values() if p.name == proc_id), None)
        if proc is None:
            raise SDLCError(f"no managed process {proc_id!r}")
        return proc

    def stop(self, proc_id: str) -> dict[str, Any]:
        proc = self.get(proc_id)
        if proc.popen.poll() is None:
            self._kill_tree(proc.popen)
        return proc.info()

    def list(self) -> list[dict[str, Any]]:
        return [p.info() for p in self.procs.values()]

    def stop_all(self) -> None:
        for p in self.procs.values():
            if p.popen.poll() is None:
                with contextlib.suppress(Exception):
                    self._kill_tree(p.popen)

    @staticmethod
    def _kill_tree(popen: subprocess.Popen[bytes]) -> None:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(popen.pid)],  # noqa: S607
                capture_output=True,
                check=False,
                creationflags=0x08000000,
            )
        else:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(popen.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            popen.wait(timeout=10)
