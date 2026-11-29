"""Redaction of secrets from text and structured data before it is logged or returned."""

from __future__ import annotations

import re
import threading
from collections.abc import Iterable
from typing import Any

REDACTED = "***REDACTED***"

_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),  # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),  # Slack
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),  # common API key shape
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),  # JWT
    # scheme://user:password@host
    re.compile(r"(?<=://)([^:/\s@]+):([^@\s/]+)(?=@)"),
]

# key=value / "key": "value" where the key looks secret.
_KV = re.compile(
    r"(?i)(\b[\w.-]*(?:password|passwd|pwd|secret|token|api[_-]?key|private[_-]?key|access[_-]?key)[\w.-]*"
    r"\b[\"']?\s*[:=]\s*[\"']?)([^\s\"',;]{3,})"
)

SECRET_KEY_HINTS = ("password", "passwd", "secret", "token", "api_key", "apikey", "private_key", "credential")


def _looks_secret_key(key: str) -> bool:
    k = key.lower().replace("-", "_")
    return any(h in k for h in SECRET_KEY_HINTS)


class Redactor:
    """Pattern-based redaction plus exact redaction of registered secret values."""

    def __init__(self) -> None:
        self._known: set[str] = set()
        self._lock = threading.Lock()

    def register(self, values: Iterable[str]) -> None:
        with self._lock:
            for v in values:
                if v and len(v) >= 4:
                    self._known.add(v)

    def text(self, value: str) -> str:
        if not value:
            return value
        with self._lock:
            known = sorted(self._known, key=len, reverse=True)
        for secret in known:
            value = value.replace(secret, REDACTED)
        for pat in _PATTERNS:
            if pat.groups == 2:
                value = pat.sub(lambda m: f"{m.group(1)}:{REDACTED}", value)
            else:
                value = pat.sub(REDACTED, value)
        return _KV.sub(lambda m: m.group(1) + REDACTED, value)

    def data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            out: dict[Any, Any] = {}
            for k, v in value.items():
                if (
                    isinstance(k, str)
                    and _looks_secret_key(k)
                    and isinstance(v, str | int | float)
                    and v != ""
                ):
                    out[k] = REDACTED
                else:
                    out[k] = self.data(v)
            return out
        if isinstance(value, list | tuple):
            return [self.data(v) for v in value]
        return value
