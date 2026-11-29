"""Audit log: records every tool call (redacted) as an append-only row.

Recording happens in an MCP server middleware so no tool can forget it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import select

from sdlc_forge.core.redact import Redactor
from sdlc_forge.db.models import AuditEvent
from sdlc_forge.db.session import Database

log = logging.getLogger(__name__)


def _sha256(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json", by_alias=True, exclude_none=True)
    try:
        blob = json.dumps(value, sort_keys=True, default=str).encode()
    except (TypeError, ValueError):
        blob = repr(value).encode()
    return hashlib.sha256(blob).hexdigest()


def _is_error(result: Any) -> bool:
    if isinstance(result, BaseModel):
        return bool(getattr(result, "is_error", False))
    if isinstance(result, Mapping):
        return bool(result.get("isError") or result.get("is_error"))
    return False


def _error_text(result: Any) -> str | None:
    content = getattr(result, "content", None)
    if content is None and isinstance(result, Mapping):
        content = result.get("content")
    if not content:
        return None
    first = content[0]
    text = getattr(first, "text", None)
    if text is None and isinstance(first, Mapping):
        text = first.get("text")
    return str(text)[:2000] if text else None


class AuditLog:
    def __init__(self, db: Database, redactor: Redactor) -> None:
        self.db = db
        self.redactor = redactor

    def record(
        self,
        *,
        tool: str,
        args: Mapping[str, Any] | None,
        outcome: str,
        duration_ms: float,
        result: Any = None,
        error: str | None = None,
        actor: str = "mcp-client",
    ) -> None:
        args = dict(args or {})
        project = args.get("project") if isinstance(args.get("project"), str) else None
        try:
            with self.db.session() as s:
                s.add(
                    AuditEvent(
                        tool=tool,
                        project=project,
                        actor=actor,
                        args_redacted=self.redactor.data(args),
                        outcome=outcome,
                        error=self.redactor.text(error) if error else None,
                        result_sha256=_sha256(result),
                        duration_ms=round(duration_ms, 2),
                    )
                )
        except Exception:  # auditing must never break a tool call
            log.exception("failed to write audit event for %s", tool)

    def query(
        self,
        *,
        tool: str | None = None,
        project: str | None = None,
        outcome: str | None = None,
        since: datetime | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        stmt = select(AuditEvent).order_by(AuditEvent.occurred_at.desc(), AuditEvent.id.desc())
        if tool:
            stmt = stmt.where(AuditEvent.tool == tool)
        if project:
            stmt = stmt.where(AuditEvent.project == project)
        if outcome:
            stmt = stmt.where(AuditEvent.outcome == outcome)
        if since:
            stmt = stmt.where(AuditEvent.occurred_at >= since)
        stmt = stmt.limit(max(1, min(limit, 500)))
        with self.db.session() as s:
            return [
                {
                    "id": e.id,
                    "occurred_at": e.occurred_at.isoformat(),
                    "tool": e.tool,
                    "project": e.project,
                    "actor": e.actor,
                    "args": e.args_redacted,
                    "outcome": e.outcome,
                    "error": e.error,
                    "result_sha256": e.result_sha256,
                    "duration_ms": e.duration_ms,
                }
                for e in s.scalars(stmt)
            ]

    def middleware(self) -> Any:
        """An MCP ``ServerMiddleware`` that audits ``tools/call`` requests."""
        audit = self

        async def audit_middleware(ctx: Any, call_next: Any) -> Any:
            if ctx.method != "tools/call" or ctx.request_id is None:
                return await call_next(ctx)
            params = ctx.params or {}
            name = str(params.get("name", "?"))
            args = params.get("arguments") or {}
            start = time.perf_counter()
            try:
                result = await call_next(ctx)
            except Exception as exc:
                audit.record(
                    tool=name,
                    args=args,
                    outcome="error",
                    duration_ms=(time.perf_counter() - start) * 1000,
                    error=repr(exc),
                )
                raise
            is_err = _is_error(result)
            audit.record(
                tool=name,
                args=args,
                outcome="error" if is_err else "ok",
                duration_ms=(time.perf_counter() - start) * 1000,
                result=result,
                error=_error_text(result) if is_err else None,
            )
            return result

        return audit_middleware
