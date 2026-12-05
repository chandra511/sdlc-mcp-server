"""Safe writing of generated code.

Each generated file has a *mode*:

* ``owned``: the generator owns the file. It is rewritten on regeneration, but only if the user has not
  edited it since the last generation (tracked by hash in ``.sdlc/generated.json``). If the user edited it,
  regions between ``# sdlc-forge:begin <id>`` / ``# sdlc-forge:end <id>`` markers are refreshed and
  everything else is kept; a file without markers is left alone and reported as a conflict.
* ``once``: written only if the file does not exist (scaffolding the user is expected to edit).

Nothing is ever deleted. ``force=True`` overwrites conflicts.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from sdlc_forge.core.workspace import Workspace

Mode = Literal["owned", "once"]
MANIFEST = ".sdlc/generated.json"
GITLEAKS_CONFIG = ".gitleaks.toml"
# The manifest maps generated file names (auth.py, tokens.ts...) to content hashes, which gitleaks' generic
# API-key rule reports as secrets. Projects get this config (default rules + that one path) unless they have
# their own; it is read by the pre-commit hook, gitleaks in CI and secret_scan.
GITLEAKS_TOML = r"""# Created by SDLC Forge; yours to edit.
[extend]
useDefault = true

[allowlist]
description = "SDLC Forge bookkeeping: content hashes of generated files, not secrets"
paths = ['''^\.sdlc/generated\.json$''']
"""
_REGION = re.compile(
    r"(?P<indent>[ \t]*)(?P<c>#|//) sdlc-forge:begin (?P<id>[\w.:-]+)\n"
    r"(?P<body>.*?)(?P=indent)(?P=c) sdlc-forge:end (?P=id)",
    re.S,
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.replace("\r\n", "\n").encode()).hexdigest()


@dataclass(frozen=True)
class GenFile:
    path: str  # relative to the project root, POSIX style
    content: str
    mode: Mode = "owned"


@dataclass
class GenReport:
    created: list[str] = field(default_factory=list)
    updated: list[str] = field(default_factory=list)
    merged: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # "once" files that already exist
    conflicts: list[str] = field(default_factory=list)
    diffs: dict[str, str] = field(default_factory=dict)

    def as_dict(self, include_diffs: bool = False) -> dict[str, object]:
        out: dict[str, object] = {
            "created": self.created,
            "updated": self.updated,
            "merged_regions": self.merged,
            "unchanged": len(self.unchanged),
            "kept_existing": self.kept,
            "conflicts": self.conflicts,
        }
        if self.conflicts:
            out["conflict_help"] = (
                "These generated files were edited by hand and have no sdlc-forge regions to refresh, so "
                "they "
                "were left as they are. Move your changes into the service layer, or pass force=true to "
                "overwrite them."
            )
        if include_diffs:
            out["diffs"] = self.diffs
        return out


def merge_regions(existing: str, generated: str) -> str | None:
    """Replace the marked regions of ``existing`` with those of ``generated``. ``None`` if no regions."""
    new_regions = {m.group("id"): m.group(0) for m in _REGION.finditer(generated)}
    if not new_regions or not _REGION.search(existing):
        return None

    def repl(m: re.Match[str]) -> str:
        return new_regions.get(m.group("id"), m.group(0))

    return _REGION.sub(repl, existing)


class CodeWriter:
    def __init__(self, workspace: Workspace, slug: str) -> None:
        self.workspace = workspace
        self.slug = slug
        self.manifest_path = workspace.project_path(slug, MANIFEST)
        self.manifest: dict[str, str] = {}
        if self.manifest_path.is_file():
            try:
                self.manifest = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.manifest = {}

    def _path(self, rel: str) -> Path:
        return self.workspace.project_path(self.slug, rel)

    def write(self, files: list[GenFile], *, dry_run: bool = False, force: bool = False) -> GenReport:
        report = GenReport()
        for f in files:
            path = self._path(f.path)
            content = f.content if f.content.endswith("\n") else f.content + "\n"
            if not path.exists():
                res = self.workspace.write_text(path, content, dry_run=dry_run)
                report.created.append(f.path)
                if dry_run and res.diff:
                    report.diffs[f.path] = res.diff
                self.manifest[f.path] = _sha(content)
                continue
            if f.mode == "once":
                report.kept.append(f.path)
                continue
            current = path.read_text(encoding="utf-8")
            if _sha(current) == _sha(content):
                report.unchanged.append(f.path)
                self.manifest[f.path] = _sha(content)
                continue
            untouched = self.manifest.get(f.path) == _sha(current)
            if untouched or force:
                res = self.workspace.write_text(path, content, dry_run=dry_run)
                report.updated.append(f.path)
                if dry_run and res.diff:
                    report.diffs[f.path] = res.diff
                self.manifest[f.path] = _sha(content)
                continue
            merged = merge_regions(current, content)
            if merged is not None:
                if merged != current:
                    res = self.workspace.write_text(path, merged, dry_run=dry_run)
                    report.merged.append(f.path)
                    if dry_run and res.diff:
                        report.diffs[f.path] = res.diff
                else:
                    report.unchanged.append(f.path)
                continue
            report.conflicts.append(f.path)
        if not dry_run:
            self.workspace.write_text(self.manifest_path, json.dumps(self.manifest, indent=2, sort_keys=True))
            leaks = self._path(GITLEAKS_CONFIG)
            if not leaks.exists():
                self.workspace.write_text(leaks, GITLEAKS_TOML)
        return report
