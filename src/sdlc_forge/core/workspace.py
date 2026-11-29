"""Workspace: every file the server touches lives under ``workspace_root``.

Paths are resolved (following symlinks) and must stay inside the root. Project
folders are ``<root>/<slug>``. Writes are atomic and can be previewed as a diff.
"""

from __future__ import annotations

import difflib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from sdlc_forge.core.errors import WorkspaceError

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
RESERVED_SLUGS = {
    ".sdlc",
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(10)),
    *(f"lpt{i}" for i in range(10)),
}
MAX_WRITE_BYTES = 5 * 1024 * 1024


def slugify(name: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    s = re.sub(r"-{2,}", "-", s)[:63].strip("-")
    if not s:
        raise WorkspaceError(f"cannot derive a slug from {name!r}")
    return s


def validate_slug(slug: str) -> str:
    if not SLUG_RE.match(slug) or slug in RESERVED_SLUGS:
        raise WorkspaceError(f"invalid project slug {slug!r}: use 1-63 lowercase letters, digits and hyphens")
    return slug


@dataclass(frozen=True)
class WriteResult:
    path: str
    changed: bool
    created: bool
    bytes: int
    diff: str | None = None
    written: bool = True


class Workspace:
    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()

    def ensure(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".sdlc" / "logs").mkdir(parents=True, exist_ok=True)

    # ---- path resolution -------------------------------------------------
    def _check_relative(self, rel: str | os.PathLike[str]) -> str:
        raw = os.fspath(rel)
        if "\x00" in raw:
            raise WorkspaceError("path contains a NUL byte")
        if (
            PureWindowsPath(raw).drive
            or PureWindowsPath(raw).is_absolute()
            or PurePosixPath(raw).is_absolute()
        ):
            raise WorkspaceError(f"absolute paths are not allowed: {raw!r}")
        parts = re.split(r"[\\/]+", raw)
        if any(p == ".." for p in parts):
            raise WorkspaceError(f"parent-directory segments are not allowed: {raw!r}")
        # Windows alternate data streams / device names.
        if any(":" in p for p in parts):
            raise WorkspaceError(f"':' is not allowed in path segments: {raw!r}")
        return raw

    def _inside(self, candidate: Path, base: Path) -> Path:
        resolved = candidate.resolve()
        if resolved != base and not resolved.is_relative_to(base):
            raise WorkspaceError(f"path escapes the workspace: {candidate}")
        return resolved

    def resolve(self, rel: str | os.PathLike[str] = "") -> Path:
        """Resolve a path relative to the workspace root."""
        rel = self._check_relative(rel)
        return self._inside(self.root / rel, self.root)

    def project_dir(self, slug: str) -> Path:
        validate_slug(slug)
        return self._inside(self.root / slug, self.root)

    def project_path(self, slug: str, rel: str | os.PathLike[str] = "") -> Path:
        base = self.project_dir(slug)
        rel = self._check_relative(rel)
        return self._inside(base / rel, base)

    def relative(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    # ---- file operations -------------------------------------------------
    def read_text(self, path: Path, max_bytes: int = MAX_WRITE_BYTES) -> str:
        self._inside(path, self.root)
        if not path.is_file():
            raise WorkspaceError(f"not a file: {self.relative(path)}")
        if path.stat().st_size > max_bytes:
            raise WorkspaceError(f"file is larger than {max_bytes} bytes: {self.relative(path)}")
        return path.read_text(encoding="utf-8")

    def write_text(
        self, path: Path, content: str, *, dry_run: bool = False, overwrite: bool = True
    ) -> WriteResult:
        """Atomically write ``content``. With ``dry_run`` return a unified diff instead."""
        self._inside(path, self.root)
        data = content.encode("utf-8")
        if len(data) > MAX_WRITE_BYTES:
            raise WorkspaceError(f"refusing to write more than {MAX_WRITE_BYTES} bytes")
        exists = path.exists()
        if exists and not path.is_file():
            raise WorkspaceError(f"not a regular file: {self.relative(path)}")
        old = path.read_text(encoding="utf-8") if exists else ""
        changed = old != content
        rel = self.relative(path) if exists else path.relative_to(self.root).as_posix()
        if exists and changed and not overwrite:
            raise WorkspaceError(f"file exists and overwrite is false: {rel}")
        diff = None
        if dry_run or changed:
            diff = "".join(
                difflib.unified_diff(
                    old.splitlines(keepends=True),
                    content.splitlines(keepends=True),
                    fromfile=f"a/{rel}" if exists else "/dev/null",
                    tofile=f"b/{rel}",
                )
            )
        if dry_run:
            return WriteResult(rel, changed, not exists, len(data), diff, written=False)
        if changed:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._inside(path.parent, self.root)
            fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                os.replace(tmp, path)
            except BaseException:
                Path(tmp).unlink(missing_ok=True)
                raise
        return WriteResult(rel, changed, not exists, len(data), diff if changed else None)

    def list_dir(self, path: Path, max_entries: int = 500) -> list[dict[str, object]]:
        self._inside(path, self.root)
        if not path.is_dir():
            raise WorkspaceError(f"not a directory: {self.relative(path)}")
        out: list[dict[str, object]] = []
        for entry in sorted(path.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower())):
            if len(out) >= max_entries:
                break
            out.append(
                {
                    "name": entry.name,
                    "type": "dir" if entry.is_dir() else "file",
                    "size": entry.stat().st_size if entry.is_file() else None,
                }
            )
        return out
