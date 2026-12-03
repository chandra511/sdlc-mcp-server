"""Background jobs: run any enabled tool as an asyncio task so long work (deploys, test runs, scans) does not
hit a client's request timeout. Jobs call the tool through the server (same argument validation, same
confirmation tokens) and are audited with the actor ``background-job``. They live in memory: a server restart
forgets them, and cancels the work they were doing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.ids import new_ulid

if TYPE_CHECKING:
    from sdlc_forge.core.audit import AuditLog
    from sdlc_forge.core.redact import Redactor

MAX_RUNNING = 4
MAX_KEPT = 200
MAX_RESULT_CHARS = 60_000
NOT_AS_JOB = ("job_start", "job_status", "job_list", "job_cancel")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass
class Job:
    id: str
    tool: str
    args: dict[str, Any]  # redacted copy, for display
    status: str = "running"  # running | succeeded | failed | cancelled
    created_at: str = field(default_factory=_now)
    finished_at: str | None = None
    duration_seconds: float | None = None
    result: Any = None
    error: str | None = None
    task: asyncio.Task[None] | None = None
    started: float = field(default_factory=time.monotonic)

    def summary(self, include_result: bool = False) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.id,
            "tool": self.tool,
            "args": self.args,
            "status": self.status,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "duration_seconds": self.duration_seconds
            if self.duration_seconds is not None
            else round(time.monotonic() - self.started, 1),
        }
        if self.error:
            out["error"] = self.error
        if include_result and self.result is not None:
            out["result"] = self.result
        return out


class JobManager:
    def __init__(self, server: Any, audit: AuditLog, redactor: Redactor) -> None:
        self.server = server
        self.audit = audit
        self.redactor = redactor
        self.jobs: OrderedDict[str, Job] = OrderedDict()

    def running(self) -> list[Job]:
        return [j for j in self.jobs.values() if j.status == "running"]

    async def start(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool in NOT_AS_JOB:
            raise SDLCError(f"{tool} cannot run as a background job")
        known = {t.name for t in await self.server.list_tools()}
        if tool not in known:
            raise SDLCError(f"no enabled tool {tool!r} (enable its toolset with toolsets_enable)")
        if len(self.running()) >= MAX_RUNNING:
            raise SDLCError(f"{MAX_RUNNING} jobs are already running; wait for one or cancel it (job_cancel)")
        job = Job(id=new_ulid(), tool=tool, args=self.redactor.data(dict(arguments)))
        self.jobs[job.id] = job
        while len(self.jobs) > MAX_KEPT:
            oldest = next(iter(self.jobs))
            if self.jobs[oldest].status == "running":
                break
            self.jobs.pop(oldest)
        job.task = asyncio.create_task(self._run(job, dict(arguments)), name=f"job-{job.id}")
        return job.summary()

    async def _run(self, job: Job, arguments: dict[str, Any]) -> None:
        start = time.perf_counter()
        outcome, error, result = "ok", None, None
        try:
            res = await self.server.call_tool(job.tool, arguments)
            if getattr(res, "is_error", False):
                outcome = "error"
                error = " ".join(getattr(c, "text", "") for c in res.content or [])[:2000] or "tool error"
            else:
                sc = getattr(res, "structured_content", None)
                if isinstance(sc, dict) and set(sc) == {"result"}:
                    sc = sc["result"]
                result = sc if sc is not None else [getattr(c, "text", None) for c in res.content or []]
        except asyncio.CancelledError:
            outcome, error = "cancelled", "cancelled by job_cancel"
        except Exception as exc:  # a tool crash must end the job, not the server
            outcome, error = "error", str(exc)[:2000] or exc.__class__.__name__
        elapsed = time.perf_counter() - start
        text = json.dumps(result, default=str) if result is not None else ""
        if len(text) > MAX_RESULT_CHARS:
            result = {"truncated": True, "preview": text[:MAX_RESULT_CHARS]}
        job.result = result
        job.error = self.redactor.text(error) if error else None
        job.status = {"ok": "succeeded", "error": "failed", "cancelled": "cancelled"}[outcome]
        job.finished_at = _now()
        job.duration_seconds = round(elapsed, 1)
        self.audit.record(
            tool=job.tool,
            args=arguments,
            outcome="ok" if outcome == "ok" else "error",
            duration_ms=elapsed * 1000,
            result=result,
            error=job.error,
            actor="background-job",
        )

    def get(self, job_id: str) -> Job:
        job = self.jobs.get(job_id)
        if job is None:
            raise SDLCError(f"no job {job_id!r} (jobs are kept in memory until the server restarts)")
        return job

    async def cancel(self, job_id: str) -> dict[str, Any]:
        job = self.get(job_id)
        if job.status != "running" or job.task is None:
            return {**job.summary(), "note": f"job already {job.status}"}
        job.task.cancel()
        with contextlib.suppress(asyncio.CancelledError, TimeoutError):
            await asyncio.wait_for(asyncio.shield(job.task), timeout=30)
        if job.task.cancelled() and job.status == "running":  # cancelled before it started
            job.status, job.error, job.finished_at = "cancelled", "cancelled by job_cancel", _now()
        return job.summary()

    async def wait(self, job_id: str, timeout: float) -> Job:
        """Wait up to ``timeout`` seconds for a job to finish (for job_status(wait_seconds=...))."""
        job = self.get(job_id)
        if job.task is not None and job.status == "running" and timeout > 0:
            # only the timeout is expected: _run handles the job's own cancellation
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(job.task), timeout=timeout)
        return job
