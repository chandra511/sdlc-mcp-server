"""Hotfix flow on a real git repository: hotfix_start branches from the release tag, hotfix_finish merges the
released fix back into main (or reports conflicts and changes nothing)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
from mcp import Client

from sdlc_forge.app import App

from .test_phase3_backend import call, fails

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout.strip()


def commit_file(root: Path, name: str, text: str, message: str) -> None:
    (root / name).write_text(text, encoding="utf-8")
    git(root, "add", name)
    git(root, "commit", "-q", "-m", message)


async def _released_project(c: Client, app: App) -> tuple[str, Path]:
    slug = (await call(c, "project_create", name="Hot Shop"))["slug"]
    root = app.workspace.project_dir(slug)
    git(root, "config", "user.email", "test@example.com")
    git(root, "config", "user.name", "Test")
    commit_file(root, "app.txt", "v1\n", "feat: first release")
    git(root, "tag", "v0.1.0")
    return slug, root


async def test_hotfix_finish_merges_the_released_fix_into_main(app: App) -> None:
    async with Client(app.server) as c:
        slug, root = await _released_project(c, app)
        started = await call(c, "hotfix_start", project=slug, base_version="0.1.0")
        assert started["branch"] == "hotfix/0.1.1" and git(root, "branch", "--show-current") == "hotfix/0.1.1"
        assert any("hotfix_finish" in step for step in started["next_steps"])
        commit_file(root, "fix.txt", "fixed\n", "fix: urgent bug")

        assert "not tagged yet" in await fails(c, "hotfix_finish", project=slug, version="0.1.1")
        git(root, "tag", "v0.1.1")  # what release_publish does
        git(root, "switch", "-q", "main")
        commit_file(root, "feature.txt", "next\n", "feat: work on main meanwhile")
        (root / "app.txt").write_text("dirty\n", encoding="utf-8")
        assert "uncommitted changes" in await fails(c, "hotfix_finish", project=slug, version="0.1.1")
        git(root, "checkout", "--", "app.txt")

        done = await call(c, "hotfix_finish", project=slug, version="0.1.1")
        assert done["merged"] and done["into"] == "main" and done["branch_deleted"], done
        assert git(root, "branch", "--show-current") == "main"
        assert (root / "fix.txt").is_file() and (root / "feature.txt").is_file()
        assert "hotfix/0.1.1" not in git(root, "branch", "--list")
        assert "no branch hotfix/0.1.1" in await fails(c, "hotfix_finish", project=slug, version="0.1.1")


async def test_hotfix_finish_conflict_changes_nothing(app: App) -> None:
    async with Client(app.server) as c:
        slug, root = await _released_project(c, app)
        await call(c, "hotfix_start", project=slug, base_version="0.1.0")
        commit_file(root, "app.txt", "v1 fixed\n", "fix: change the same line")
        git(root, "tag", "v0.1.1")
        git(root, "switch", "-q", "main")
        commit_file(root, "app.txt", "v2 on main\n", "feat: change it on main too")
        before = git(root, "rev-parse", "HEAD")

        out = await call(c, "hotfix_finish", project=slug, version="0.1.1")
        assert not out["merged"] and out["conflicts"] == ["app.txt"], out
        assert git(root, "rev-parse", "HEAD") == before and not git(
            root, "status", "--porcelain", "--untracked-files=no"
        )
        assert "hotfix/0.1.1" in git(root, "branch", "--list")
        assert "no branch develop" in await fails(
            c, "hotfix_finish", project=slug, version="0.1.1", into="develop"
        )
