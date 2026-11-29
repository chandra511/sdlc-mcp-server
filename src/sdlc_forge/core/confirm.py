"""Two-step confirmation for dangerous actions.

A tool first calls ``request`` and returns the plan plus a short-lived,
single-use token to the client. The user approves, the client calls the tool
again with ``confirm_token``, and the tool calls ``consume`` with the *same*
action and parameters. A token bound to other parameters is rejected, so an
approval for ``deploy staging`` cannot be replayed as ``deploy prod``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any

from sdlc_forge.core.errors import ConfirmationError


def _fingerprint(action: str, params: dict[str, Any]) -> str:
    blob = json.dumps({"action": action, "params": params}, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()


@dataclass
class _Pending:
    fingerprint: str
    action: str
    summary: str
    expires_at: float


@dataclass(frozen=True)
class ConfirmationRequest:
    action: str
    summary: str
    confirm_token: str
    expires_in_seconds: int

    def as_result(self, plan: Any = None) -> dict[str, Any]:
        return {
            "status": "confirmation_required",
            "action": self.action,
            "summary": self.summary,
            "plan": plan,
            "confirm_token": self.confirm_token,
            "expires_in_seconds": self.expires_in_seconds,
            "next_step": "Show the summary to the user. Only if they approve, call the same tool again "
            "with identical arguments plus confirm_token.",
        }


class ConfirmationService:
    def __init__(self, ttl_seconds: int = 300, required_actions: list[str] | None = None) -> None:
        self.ttl = ttl_seconds
        self.required_actions = set(required_actions or [])
        self._key = secrets.token_bytes(32)
        self._pending: dict[str, _Pending] = {}
        self._lock = threading.Lock()

    def is_required(self, action: str, qualifier: str | None = None) -> bool:
        return action in self.required_actions or (
            qualifier is not None and f"{action}:{qualifier}" in self.required_actions
        )

    def request(self, action: str, params: dict[str, Any], summary: str) -> ConfirmationRequest:
        self._gc()
        nonce = secrets.token_urlsafe(18)
        sig = hmac.new(self._key, nonce.encode(), hashlib.sha256).hexdigest()[:16]
        token = f"cf_{nonce}.{sig}"
        with self._lock:
            self._pending[token] = _Pending(
                _fingerprint(action, params), action, summary, time.time() + self.ttl
            )
        return ConfirmationRequest(action, summary, token, self.ttl)

    def consume(self, token: str, action: str, params: dict[str, Any]) -> None:
        nonce, _, sig = token.removeprefix("cf_").partition(".")
        expected = hmac.new(self._key, nonce.encode(), hashlib.sha256).hexdigest()[:16]
        if not token.startswith("cf_") or not hmac.compare_digest(sig, expected):
            raise ConfirmationError("invalid confirm_token")
        with self._lock:
            pending = self._pending.pop(token, None)
        if pending is None:
            raise ConfirmationError("confirm_token is unknown or was already used; request a new one")
        if pending.expires_at < time.time():
            raise ConfirmationError("confirm_token expired; request a new one")
        if pending.fingerprint != _fingerprint(action, params):
            raise ConfirmationError(
                "confirm_token was issued for a different action or different arguments; request a new one"
            )

    def _gc(self) -> None:
        now = time.time()
        with self._lock:
            for t in [t for t, p in self._pending.items() if p.expires_at < now]:
                del self._pending[t]
