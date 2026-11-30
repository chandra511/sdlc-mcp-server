"""Secret encryption at rest (Fernet / AES-128-CBC + HMAC-SHA256).

The key comes from the SDLC_MASTER_KEY environment variable, or from a key file created on first use in the
server's state folder (readable only by the current user where the OS supports it). Keep a copy of the key:
the
secrets cannot be decrypted without it."""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from sdlc_forge.core.errors import SDLCError


class Vault:
    def __init__(self, state_dir: Path, redactor: object | None = None) -> None:
        self.key_file = state_dir / "master.key"
        self.redactor = redactor
        self._fernet: Fernet | None = None

    def _key(self) -> bytes:
        env = os.environ.get("SDLC_MASTER_KEY")
        if env:
            try:
                Fernet(env.encode())
            except ValueError as exc:
                raise SDLCError(
                    "SDLC_MASTER_KEY is not a valid Fernet key (32 url-safe base64 bytes)"
                ) from exc
            return env.encode()
        if self.key_file.is_file():
            return self.key_file.read_bytes().strip()
        key = Fernet.generate_key()
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(key)
        return key

    @property
    def fernet(self) -> Fernet:
        if self._fernet is None:
            self._fernet = Fernet(self._key())
        return self._fernet

    def encrypt(self, value: str) -> str:
        self._register(value)
        return self.fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt(self, token: str) -> str:
        try:
            value = self.fernet.decrypt(token.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise SDLCError(
                "a secret could not be decrypted: the master key changed or the data is corrupt"
            ) from exc
        self._register(value)
        return value

    def _register(self, value: str) -> None:
        # Any later appearance of the value in command output or logs is redacted.
        register = getattr(self.redactor, "register", None)
        if callable(register):
            register([value])

    @staticmethod
    def fingerprint(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]

    @staticmethod
    def generate(length: int = 40) -> str:
        """A random url-safe value (no characters that need quoting in env files or URLs)."""
        raw = secrets.token_bytes(max(16, length))
        return (
            base64.urlsafe_b64encode(raw)
            .decode("ascii")
            .rstrip("=")
            .replace("-", "x")
            .replace("_", "y")[:length]
        )
