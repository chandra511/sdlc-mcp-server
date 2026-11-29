from __future__ import annotations

import os
from pathlib import Path

import pytest

from sdlc_forge.core.errors import WorkspaceError
from sdlc_forge.core.workspace import Workspace, slugify, validate_slug


@pytest.mark.parametrize(
    "rel",
    [
        "../x",
        "a/../../x",
        "..\\x",
        "C:\\Windows\\x",
        "C:x",
        "/etc/passwd",
        "\\\\server\\share",
        "a/b:stream",
        "a\x00b",
    ],
)
def test_resolve_rejects_escapes(workspace: Workspace, rel: str) -> None:
    with pytest.raises(WorkspaceError):
        workspace.resolve(rel)


def test_resolve_inside(workspace: Workspace) -> None:
    p = workspace.resolve("proj/src/a.py")
    assert p.is_relative_to(workspace.root)


def test_project_path_stays_in_project(workspace: Workspace) -> None:
    with pytest.raises(WorkspaceError):
        workspace.project_path("demo", "../other/file")
    assert workspace.project_path("demo", "a/b.txt").is_relative_to(workspace.root / "demo")


@pytest.mark.parametrize("bad", ["", "-a", "a-", "A", "a_b", "con", ".sdlc", "x" * 64, "a b"])
def test_validate_slug_rejects(bad: str) -> None:
    with pytest.raises(WorkspaceError):
        validate_slug(bad)


def test_slugify() -> None:
    assert slugify("  Task Tracker!! v2 ") == "task-tracker-v2"
    with pytest.raises(WorkspaceError):
        slugify("!!!")


def test_symlink_escape_rejected(workspace: Workspace, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    link = workspace.root / "link"
    try:
        os.symlink(outside, link, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks needs privileges on this machine")
    with pytest.raises(WorkspaceError):
        workspace.resolve("link/secret.txt")


def test_write_dry_run_then_write(workspace: Workspace) -> None:
    path = workspace.resolve("demo/README.md")
    preview = workspace.write_text(path, "hello\n", dry_run=True)
    assert not preview.written and preview.created and "+hello" in (preview.diff or "")
    assert not path.exists()

    first = workspace.write_text(path, "hello\n")
    assert first.written and first.changed and path.read_text(encoding="utf-8") == "hello\n"

    same = workspace.write_text(path, "hello\n")
    assert not same.changed and same.diff is None

    with pytest.raises(WorkspaceError):
        workspace.write_text(path, "changed\n", overwrite=False)

    upd = workspace.write_text(path, "hello\nworld\n")
    assert upd.changed and "+world" in (upd.diff or "")
    assert not list(path.parent.glob(".tmp-*")), "temp files must not be left behind"


def test_list_dir(workspace: Workspace) -> None:
    workspace.write_text(workspace.resolve("d/b.txt"), "x")
    workspace.resolve("d/sub").mkdir()
    entries = workspace.list_dir(workspace.resolve("d"))
    assert [e["name"] for e in entries] == ["sub", "b.txt"]
