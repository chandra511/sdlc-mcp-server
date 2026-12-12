"""Resource-updated events: after a tool changes state, tell listening clients which resources changed.

Clients receive them through ``subscriptions/listen`` (MCP 2026-07-28). The middleware maps a successful
tool call to the resource URIs it affects, e.g. ``deploy`` -> ``sdlc://projects/{slug}/environments/{env}``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from typing import Any

from mcp.server.subscriptions import ResourceUpdated, SubscriptionBus

log = logging.getLogger(__name__)

Args = dict[str, Any]


def _env(*keys: str) -> Callable[[str, Args], list[str]]:
    def uris(p: str, a: Args) -> list[str]:
        return [f"sdlc://projects/{p}/environments/{a[k]}" for k in keys if a.get(k)]

    return uris


def _release(env: str | None = None) -> Callable[[str, Args], list[str]]:
    def uris(p: str, a: Args) -> list[str]:
        out = [f"sdlc://projects/{p}/releases/{a['version']}"] if a.get("version") else []
        if env:
            out.append(f"sdlc://projects/{p}/environments/{env}")
        return out

    return uris


def _fixed(suffix: str) -> Callable[[str, Args], list[str]]:
    return lambda p, a: [f"sdlc://projects/{p}/{suffix}"]


_TESTS = _fixed("tests/latest")
_FINDINGS = _fixed("security/findings")

EVENTS: dict[str, Callable[[str, Args], list[str]]] = {
    "deploy": _env("env"),
    "rollback": _env("env"),
    "env_up": _env("env"),
    "env_down": _env("env"),
    "config_set": _env("env"),
    "feature_flag_set": _env("env"),
    "secret_set": _env("env"),
    "secret_delete": _env("env"),
    "secret_rotate": _env("env"),
    "promote": lambda p, a: _env("from_env", "to_env")(
        p, {"from_env": a.get("from_env", "staging"), "to_env": a.get("to_env", "prod")}
    ),
    "release_create": _release(),
    "release_candidate": _release("staging"),
    "release_approve": _release(),
    "release_notes": _release(),
    "release_publish": _release("prod"),
    "release_yank": _release(),
    "hotfix_finish": _release(),
    "test_run": _TESTS,
    "backend_test": _TESTS,
    "frontend_test": _TESTS,
    "frontend_e2e": _TESTS,
    "perf_test": _TESTS,
    "smoke_test": _TESTS,
    "sast_scan": _FINDINGS,
    "dependency_audit": _FINDINGS,
    "secret_scan": _FINDINGS,
    "container_scan": _FINDINGS,
    "dast_scan": _FINDINGS,
    "security_headers_check": _FINDINGS,
    "finding_triage": _FINDINGS,
}


def affected(tool: str, args: Args) -> list[str]:
    """The resource URIs a successful call of ``tool`` with ``args`` changes (status always included)."""
    mapper = EVENTS.get(tool)
    project = args.get("project")
    if mapper is None or not isinstance(project, str) or not project:
        return []
    return [*mapper(project, args), f"sdlc://projects/{project}/status"]


def _succeeded(result: Any) -> bool:
    dump = getattr(result, "model_dump", None)
    data = result if isinstance(result, dict) else dump(by_alias=True) if callable(dump) else {}
    if not isinstance(data, dict) or data.get("isError") or data.get("is_error"):
        return False
    structured = data.get("structuredContent") or data.get("structured_content") or {}
    return not (isinstance(structured, dict) and structured.get("status") == "confirmation_required")


def middleware(bus: SubscriptionBus) -> Any:
    """An MCP ``ServerMiddleware`` that publishes ``ResourceUpdated`` events after state-changing tools."""

    async def notify_middleware(ctx: Any, call_next: Any) -> Any:
        result = await call_next(ctx)
        if ctx.method != "tools/call":
            return result
        params = ctx.params or {}
        uris = affected(str(params.get("name", "")), params.get("arguments") or {})
        if uris and _succeeded(result):
            for uri in uris:
                with contextlib.suppress(Exception):
                    await bus.publish(ResourceUpdated(uri=uri))
            log.debug("resources updated: %s", uris)
        return result

    return notify_middleware
