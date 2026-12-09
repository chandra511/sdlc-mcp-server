"""Safe process runner.

* argv lists only, never a shell
* executable must be on the allowlist; per-executable rules can deny or
  require confirmation for specific subcommands
* cwd must be inside the workspace
* environment is scrubbed to an allowlist
* timeouts kill the whole process tree (``taskkill /T`` on Windows,
  process groups on POSIX)
* output is capped and redacted; the full (redacted) log is saved to disk
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shutil
import signal
import sys
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from sdlc_forge.config import RunnerSettings
from sdlc_forge.core.errors import CommandNotAllowedError, PolicyError
from sdlc_forge.core.ids import new_ulid
from sdlc_forge.core.redact import Redactor
from sdlc_forge.core.workspace import Workspace

IS_WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class CommandRule:
    """Rules for one executable. Subcommand patterns are matched against the
    leading non-flag arguments, e.g. ``("push",)`` or ``("system", "prune")``."""

    deny: tuple[tuple[str, ...], ...] = ()
    confirm: tuple[tuple[str, ...], ...] = ()
    deny_flags: tuple[str, ...] = ()
    # Global flags that take a separate value (``-n prod``); their value is not a subcommand word.
    value_flags: tuple[str, ...] = ()
    # Case-insensitive fragments refused anywhere in the arguments (e.g. ssh -o ProxyCommand=...).
    deny_values: tuple[str, ...] = ()


DEFAULT_RULES: dict[str, CommandRule] = {
    "python": CommandRule(deny_flags=("-c",)),
    "pip": CommandRule(),
    "uv": CommandRule(),
    "pytest": CommandRule(),
    "ruff": CommandRule(),
    "mypy": CommandRule(),
    "alembic": CommandRule(confirm=(("downgrade",),)),
    "node": CommandRule(deny_flags=("-e", "--eval", "-p", "--print")),
    "npm": CommandRule(confirm=(("publish",),)),
    "npx": CommandRule(),
    "pnpm": CommandRule(confirm=(("publish",),)),
    "git": CommandRule(
        confirm=(("push",), ("reset",), ("clean",), ("filter-branch",), ("filter-repo",)),
        deny=(("config", "--global"), ("config", "--system")),
        # -c/-C/--git-dir could redirect config, hooks or the repository outside the workspace.
        deny_flags=("-c", "-C", "--git-dir", "--work-tree", "--exec-path", "--config-env"),
        value_flags=("--namespace",),
    ),
    "gh": CommandRule(
        confirm=(
            ("pr", "merge"),
            ("release", "create"),
            ("repo", "delete"),
            ("repo", "create"),
            # tracker sync writes to GitHub Issues only after the user approved the plan
            ("issue", "create"),
            ("issue", "edit"),
            ("issue", "close"),
            ("issue", "reopen"),
            ("issue", "comment"),
            ("issue", "delete"),
            ("issue", "transfer"),
            ("label", "create"),
            ("label", "edit"),
            ("label", "delete"),
        ),
        value_flags=("-R", "--repo"),
    ),
    "docker": CommandRule(
        confirm=(("push",), ("system", "prune"), ("volume", "rm"), ("volume", "prune"), ("image", "prune")),
        deny_flags=("--privileged",),
        value_flags=("-H", "--host", "--context", "--config", "-l", "--log-level"),
    ),
    "kubectl": CommandRule(
        confirm=(("apply",), ("delete",), ("rollout", "undo"), ("scale",), ("patch",), ("replace",)),
        value_flags=(
            "-n",
            "--namespace",
            "--context",
            "--kubeconfig",
            "--cluster",
            "--user",
            "-s",
            "--server",
        ),
    ),
    "helm": CommandRule(
        confirm=(("install",), ("upgrade",), ("uninstall",), ("rollback",)),
        value_flags=("-n", "--namespace", "--kube-context", "--kubeconfig"),
        # a post-renderer and plugins run local programs
        deny=(("plugin",),),
        deny_flags=("--post-renderer", "--post-renderer-args"),
    ),
    # ssh-vm provider. Options that make ssh/scp run local programs are refused.
    "ssh": CommandRule(
        deny_flags=("-F", "-M", "-S"),
        deny_values=("proxycommand", "localcommand", "permitlocalcommand", "knownhostscommand"),
    ),
    "scp": CommandRule(
        deny_flags=("-F", "-S", "-J"),
        deny_values=("proxycommand", "localcommand", "permitlocalcommand", "knownhostscommand"),
    ),
    # Cloud deploy providers. Credentials come only from each CLI's own login state; we never pass or store
    # them. Commands that change cloud resources need confirmation (the deploy/down tools ask the user first,
    # and protected environments always do); flags that leak tokens into logs, redirect the API endpoint or
    # turn off TLS checks are refused, as are subcommands that print credentials or administer identities.
    "aws": CommandRule(
        confirm=(
            ("ecr", "create-repository"),
            ("ecs", "register-task-definition"),
            ("ecs", "create-service"),
            ("ecs", "update-service"),
            ("ecs", "delete-service"),
            ("ecs", "run-task"),
            ("secretsmanager", "create-secret"),
            ("secretsmanager", "put-secret-value"),
            ("logs", "create-log-group"),
            ("s3", "cp"),
            ("s3", "rm"),
        ),
        deny=(
            ("configure",),
            ("iam",),
            ("sts", "assume-role"),
            ("ecs", "execute-command"),
            ("ssm", "send-command"),
            ("ssm", "start-session"),
            ("secretsmanager", "get-secret-value"),
            ("secretsmanager", "delete-secret"),
            ("s3", "rb"),
            ("ecr", "delete-repository"),
            ("rds", "delete-db-instance"),
            ("rds", "delete-db-cluster"),
        ),
        value_flags=("--region", "--profile", "--output", "--query", "--color"),
        deny_values=("--endpoint-url", "--no-verify-ssl", "--ca-bundle", "--debug", "--no-sign-request"),
    ),
    "az": CommandRule(
        confirm=(
            ("containerapp", "create"),
            ("containerapp", "update"),
            ("containerapp", "delete"),
            ("containerapp", "revision", "activate"),
            ("containerapp", "revision", "deactivate"),
            ("containerapp", "revision", "restart"),
            ("containerapp", "ingress", "traffic"),
            ("containerapp", "job", "create"),
            ("containerapp", "job", "update"),
            ("containerapp", "job", "start"),
            ("containerapp", "job", "delete"),
            ("acr", "login"),
            ("storage", "blob", "upload"),
            ("storage", "blob", "delete"),
        ),
        deny=(
            ("login",),
            ("logout",),
            ("account", "get-access-token"),
            ("account", "set"),
            ("ad",),
            ("role",),
            ("keyvault", "secret"),
            ("group", "delete"),
            ("containerapp", "exec"),
            ("postgres", "flexible-server", "delete"),
            ("acr", "delete"),
        ),
        value_flags=("--subscription", "--output", "-o", "--query"),
        deny_values=("--debug", "--access-token", "--auth-token", "--password", "--only-show-errors=false"),
    ),
    "gcloud": CommandRule(
        confirm=(
            ("run", "services", "replace"),
            ("run", "services", "update-traffic"),
            ("run", "services", "delete"),
            ("run", "services", "add-iam-policy-binding"),
            ("run", "jobs", "replace"),
            ("run", "jobs", "execute"),
            ("run", "jobs", "delete"),
            ("artifacts", "repositories", "create"),
            ("secrets", "create"),
            ("secrets", "versions"),
            ("secrets", "update"),
            ("storage", "cp"),
            ("storage", "rm"),
            ("auth", "configure-docker"),
        ),
        deny=(
            ("auth", "login"),
            ("auth", "revoke"),
            ("auth", "print-access-token"),
            ("auth", "print-identity-token"),
            ("auth", "application-default"),
            ("config", "set"),
            ("iam",),
            ("projects", "delete"),
            ("secrets", "versions", "access"),
            ("sql", "instances"),
        ),
        value_flags=("--project", "--region", "--format", "--account", "--configuration"),
        deny_values=(
            "--log-http",
            "--access-token-file",
            "--impersonate-service-account",
            "--verbosity=debug",
            "--credential-file-override",
        ),
    ),
    "gitleaks": CommandRule(),
    "trivy": CommandRule(),
    "bandit": CommandRule(),
    "pip-audit": CommandRule(),
    "semgrep": CommandRule(),
    "actionlint": CommandRule(),
    "k6": CommandRule(),
}

ENV_PASSTHROUGH = {
    # Windows essentials
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "USERPROFILE",
    "APPDATA",
    "LOCALAPPDATA",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PROGRAMW6432",
    "COMMONPROGRAMFILES",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "USERNAME",
    "HOMEDRIVE",
    "HOMEPATH",
    "COMPUTERNAME",
    # POSIX essentials
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TZ",
    "SHELL",
    "TMPDIR",
    # tooling
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "KUBECONFIG",
    # where the cloud CLIs keep their own login state (never credentials themselves)
    "AWS_PROFILE",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AZURE_CONFIG_DIR",
    "CLOUDSDK_CONFIG",
    "CLOUDSDK_ACTIVE_CONFIG_NAME",
    "VIRTUAL_ENV",
    "NODE_OPTIONS",
    "PIP_INDEX_URL",
    "UV_INDEX_URL",
    "NPM_CONFIG_REGISTRY",
    "SSL_CERT_FILE",
    "REQUESTS_CA_BUNDLE",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
}

# Characters that cmd.exe interprets when a .bat/.cmd file is launched (BatBadBut).
_CMD_META = set('&|<>^%"\r\n!')


def executable_key(name: str) -> str:
    """Normalise ``C:\\x\\npm.cmd`` / ``npm.exe`` / ``npm`` to ``npm``."""
    base = re.split(r"[\\/]", name)[-1].lower()  # both separators, whatever the host OS
    for ext in (".exe", ".cmd", ".bat", ".com"):
        if base.endswith(ext):
            return base[: -len(ext)]
    return base


def _leading_words(args: Sequence[str], value_flags: Sequence[str] = ()) -> list[str]:
    words: list[str] = []
    skip = False
    for a in args:
        if skip:
            skip = False
            continue
        if a.startswith("-"):
            if a in value_flags:
                skip = True
            continue
        words.append(a.lower())
        if len(words) >= 3:
            break
    return words


def _matches(words: list[str], args: Sequence[str], pattern: tuple[str, ...]) -> bool:
    # Patterns may include flags (e.g. ("config", "--global")); check them in raw args.
    plain = [p for p in pattern if not p.startswith("-")]
    flags = [p for p in pattern if p.startswith("-")]
    if words[: len(plain)] != list(plain):
        return False
    lowered = [a.lower() for a in args]
    return all(f in lowered for f in flags)


@dataclass
class RunResult:
    run_id: str
    argv: list[str]
    cwd: str
    exit_code: int | None
    stdout: str
    stderr: str
    duration_seconds: float
    timed_out: bool = False
    cancelled: bool = False
    truncated: bool = False
    log_path: str | None = None
    extra: dict[str, object] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out and not self.cancelled

    def summary(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "argv": self.argv,
            "cwd": self.cwd,
            "exit_code": self.exit_code,
            "ok": self.ok,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "truncated": self.truncated,
            "duration_seconds": round(self.duration_seconds, 3),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "log_path": self.log_path,
        }


ProgressFn = Callable[[str], Awaitable[None]]


class _Capture:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.buf = bytearray()
        self.total = 0

    def feed(self, chunk: bytes) -> None:
        self.total += len(chunk)
        room = self.limit - len(self.buf)
        if room > 0:
            self.buf.extend(chunk[:room])

    @property
    def truncated(self) -> bool:
        return self.total > len(self.buf)

    def text(self) -> str:
        return self.buf.decode("utf-8", errors="replace")


class Runner:
    def __init__(
        self,
        workspace: Workspace,
        settings: RunnerSettings,
        redactor: Redactor,
        logs_dir: Path,
        rules: Mapping[str, CommandRule] | None = None,
    ) -> None:
        self.workspace = workspace
        self.settings = settings
        self.redactor = redactor
        self.logs_dir = logs_dir
        self.rules: dict[str, CommandRule] = dict(rules or DEFAULT_RULES)
        for extra in settings.extra_allowed_executables:
            self.rules.setdefault(executable_key(extra), CommandRule())
        self._sem = asyncio.Semaphore(max(1, settings.max_concurrent_processes))

    # ---- policy ----------------------------------------------------------
    def which(self, name: str) -> str | None:
        return shutil.which(name)

    @staticmethod
    def venv_python(venv_dir: Path) -> Path:
        return venv_dir / ("Scripts/python.exe" if IS_WINDOWS else "bin/python")

    def _venv_executable(self, raw: str) -> str:
        path = Path(raw)
        if not path.is_absolute():
            raise PolicyError(
                "give the bare executable name, or the absolute path of a project venv's python"
            )
        resolved = path.resolve()
        if resolved != self.workspace.root and not resolved.is_relative_to(self.workspace.root):
            raise PolicyError("executables given by path must be inside the workspace")
        parts = [p.lower() for p in path.parts]
        if (
            len(parts) < 3
            or parts[-3] != ".venv"
            or parts[-2] not in ("scripts", "bin")
            or executable_key(path.name) != "python"
        ):
            raise PolicyError(
                "only a project virtualenv interpreter (.venv/Scripts/python) may be given by path"
            )
        if not path.is_file():
            raise CommandNotAllowedError(f"virtualenv interpreter not found: {path}")
        return str(path)

    def check(self, argv: Sequence[str]) -> tuple[str, bool]:
        """Validate ``argv``. Returns (resolved executable, needs_confirmation)."""
        if not argv or not argv[0]:
            raise PolicyError("empty command")
        if any("\x00" in a for a in argv):
            raise PolicyError("NUL byte in arguments")
        key = executable_key(argv[0])
        rule = self.rules.get(key)
        if rule is None:
            raise CommandNotAllowedError(
                f"command {key!r} is not on the allowlist (allowed: {', '.join(sorted(self.rules))})"
            )
        if os.path.dirname(argv[0]):
            # Only a project's own virtualenv interpreter may be given by path.
            resolved = self._venv_executable(argv[0])
        else:
            found = shutil.which(argv[0])
            if found is None:
                raise CommandNotAllowedError(f"{key!r} is allowed but not installed (not found on PATH)")
            resolved = found
        args = list(argv[1:])
        lowered = [a.lower() for a in args]
        for flag in rule.deny_flags:
            # Short flags are case-sensitive (git -c vs -C); long flags are not.
            hay = lowered if flag.startswith("--") else args
            needle = flag.lower() if flag.startswith("--") else flag
            if any(a == needle or a.startswith(needle + "=") for a in hay):
                raise PolicyError(f"flag {flag!r} is not allowed for {key}")
        for bad in rule.deny_values:
            if any(bad in a for a in lowered):
                raise PolicyError(f"{bad!r} is not allowed in {key} arguments")
        words = _leading_words(args, rule.value_flags)
        for pattern in rule.deny:
            if _matches(words, args, pattern):
                raise PolicyError(f"'{key} {' '.join(pattern)}' is not allowed")
        needs_confirm = any(_matches(words, args, p) for p in rule.confirm)
        if IS_WINDOWS and resolved.lower().endswith((".cmd", ".bat")):
            for a in args:
                if _CMD_META & set(a):
                    raise PolicyError(
                        f"argument {a!r} contains characters that are unsafe for {os.path.basename(resolved)}"
                    )
        return resolved, needs_confirm

    def _env(self, extra: Mapping[str, str] | None) -> dict[str, str]:
        allowed = ENV_PASSTHROUGH | {e.upper() for e in self.settings.extra_env_passthrough}
        env = {k: v for k, v in os.environ.items() if k.upper() in allowed}
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["NO_COLOR"] = "1"
        env["CI"] = env.get("CI", "1")
        if extra:
            env.update(extra)
        return env

    # ---- execution -------------------------------------------------------
    async def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        confirmed: bool = False,
        progress: ProgressFn | None = None,
        secret_output: bool = False,
    ) -> RunResult:
        """``secret_output``: stdout is a credential (e.g. a registry login token). It is returned unredacted
        to the caller, which must not pass it on except to the command that needs it, and never reaches
        the log or progress messages."""
        resolved, needs_confirm = self.check(argv)
        if needs_confirm and not confirmed:
            raise PolicyError(
                f"'{' '.join(argv[:3])}' needs explicit confirmation; call it through a tool that asks for it"
            )
        cwd = self.workspace._inside(cwd, self.workspace.root)
        if not cwd.is_dir():
            raise PolicyError(f"working directory does not exist: {cwd}")
        limit = min(timeout or self.settings.default_timeout_seconds, self.settings.max_timeout_seconds)
        run_id = new_ulid()
        cmd = [resolved, *argv[1:]]
        kwargs: dict[str, object] = {}
        if IS_WINDOWS:
            kwargs["creationflags"] = 0x00000200 | 0x08000000  # NEW_PROCESS_GROUP | CREATE_NO_WINDOW
        else:
            kwargs["start_new_session"] = True

        out, err = _Capture(self.settings.max_output_bytes), _Capture(self.settings.max_output_bytes)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.logs_dir / f"run-{run_id}.log"
        start = time.monotonic()
        timed_out = cancelled = False
        exit_code: int | None = None

        async with self._sem:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(cwd),
                env=self._env(env),
                stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,  # type: ignore[arg-type]
            )
            with log_path.open("w", encoding="utf-8") as log:
                log.write(f"# argv: {self.redactor.text(' '.join(argv))}\n# cwd: {cwd}\n")

                async def pump(stream: asyncio.StreamReader | None, cap: _Capture, tag: str) -> None:
                    if stream is None:
                        return
                    while True:
                        chunk = await stream.read(8192)
                        if not chunk:
                            return
                        cap.feed(chunk)
                        if secret_output and tag == "out":
                            continue
                        text = self.redactor.text(chunk.decode("utf-8", errors="replace"))
                        log.write(
                            text
                            if tag == "out"
                            else "".join(f"[stderr] {ln}" for ln in text.splitlines(True))
                        )
                        if progress is not None:
                            last = text.strip().splitlines()[-1:] if text.strip() else []
                            if last:
                                with contextlib.suppress(Exception):
                                    await progress(last[0][:200])

                async def feed_stdin() -> None:
                    if stdin is not None and proc.stdin is not None:
                        proc.stdin.write(stdin)
                        with contextlib.suppress(ConnectionError):
                            await proc.stdin.drain()
                        proc.stdin.close()

                try:
                    await asyncio.wait_for(
                        asyncio.gather(
                            pump(proc.stdout, out, "out"),
                            pump(proc.stderr, err, "err"),
                            feed_stdin(),
                            proc.wait(),
                        ),
                        timeout=limit,
                    )
                    exit_code = proc.returncode
                except TimeoutError:
                    timed_out = True
                    await self._kill_tree(proc)
                except asyncio.CancelledError:
                    cancelled = True
                    await self._kill_tree(proc)
                    raise
                finally:
                    duration = time.monotonic() - start
                    log.write(
                        f"\n# exit_code: {proc.returncode} timed_out: {timed_out} cancelled: {cancelled} "
                        f"duration: {duration:.2f}s\n"
                    )

        return RunResult(
            run_id=run_id,
            argv=[self.redactor.text(a) for a in argv],
            cwd=self.workspace.relative(cwd) or ".",
            exit_code=exit_code,
            stdout=out.text() if secret_output else self.redactor.text(out.text()),
            stderr=self.redactor.text(err.text()),
            duration_seconds=duration,
            timed_out=timed_out,
            cancelled=cancelled,
            truncated=out.truncated or err.truncated,
            log_path=str(log_path),
        )

    async def _kill_tree(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            if sys.platform == "win32":
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/T",
                    "/F",
                    "/PID",
                    str(proc.pid),
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                    creationflags=0x08000000,
                )
                await asyncio.wait_for(killer.wait(), timeout=10)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, OSError, TimeoutError):
            pass
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=10)
