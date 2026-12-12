"""Release management: SemVer from Conventional Commits, changelog, release candidates on staging, approval,
publishing (tag, notes, artifacts with checksums, promotion to prod), yanking, hotfix branches."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.processes import ProcessManager
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.vault import Vault
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Defect, Project, Release, UserStory
from sdlc_forge.services import deploy as dp
from sdlc_forge.services import vcs
from sdlc_forge.services.common import to_dict

SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([\w.]+))?$")
SECTIONS = {
    "feat": "Added",
    "fix": "Fixed",
    "perf": "Changed",
    "refactor": "Changed",
    "revert": "Removed",
    "docs": None,
    "style": None,
    "test": None,
    "build": None,
    "ci": None,
    "chore": None,
}


def parse(version: str) -> tuple[int, int, int]:
    m = SEMVER.match(version)
    if not m:
        raise SDLCError(f"{version!r} is not a SemVer version like 1.2.3")
    return int(m.group(1)), int(m.group(2)), int(m.group(3))


def bump(version: str, kind: str) -> str:
    major, minor, patch = parse(version)
    if kind == "major":
        return f"{major + 1}.0.0"
    if kind == "minor":
        return f"{major}.{minor + 1}.0"
    if kind == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise SDLCError("kind must be major, minor, patch or auto")


def release_dict(r: Release) -> dict[str, Any]:
    d = to_dict(r)
    d["changelog"] = r.changelog[:4000]
    return d


def _get(s: Session, project: Project, version: str) -> Release:
    r = s.scalar(select(Release).where(Release.project_id == project.id, Release.version == version))
    if r is None:
        raise SDLCError(f"no release {version}; create it with release_create")
    return r


async def _has_git(workspace: Workspace, project: Project) -> bool:
    return (workspace.project_dir(project.slug) / ".git").exists()


async def last_tag(workspace: Workspace, runner: Runner, project: Project) -> str | None:
    if not await _has_git(workspace, project):
        return None
    res = await vcs._git(
        runner,
        workspace.project_dir(project.slug),
        "describe",
        "--tags",
        "--abbrev=0",
        "--match",
        "v[0-9]*.[0-9]*.[0-9]*",
        "--exclude",
        "*-rc.*",
    )
    return res.stdout.strip() or None if res.ok else None


async def commits_since(
    workspace: Workspace, runner: Runner, project: Project
) -> tuple[str | None, list[dict[str, Any]]]:
    if not await _has_git(workspace, project):
        return None, []
    tag = await last_tag(workspace, runner, project)
    commits = await vcs.log(workspace, runner, project, limit=200, ref=f"{tag}..HEAD" if tag else None)
    return tag, commits


async def version_bump(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, kind: str
) -> dict[str, Any]:
    tag, commits = await commits_since(workspace, runner, project)
    reason = kind
    if kind == "auto":
        if not commits:
            raise SDLCError(
                "no commits since the last release tag: nothing to release (or pass kind explicitly)"
            )
        if any(c["breaking"] for c in commits):
            kind = "major"
        elif any(c["type"] == "feat" for c in commits):
            kind = "minor"
        else:
            kind = "patch"
        reason = f"auto: {kind} ({len(commits)} commit(s) since {tag or 'the first commit'})"
    base = tag.lstrip("v") if tag else project.version
    new = bump(base, kind) if tag else (project.version if kind == "auto" and not tag else bump(base, kind))
    if tag and parse(new) <= parse(project.version):
        # the current version is already ahead of the last tag (e.g. built but never released): move past it
        new = bump(project.version, kind)
    old = project.version
    project.version = new
    workspace.write_text(workspace.project_path(project.slug, "VERSION"), new + "\n")
    regenerated = await _regenerate(s, workspace, project)
    return {
        "from": old,
        "to": new,
        "reason": reason,
        "last_tag": tag,
        "regenerated": regenerated,
        "note": "Version files are updated; commit them (commit with 'chore(release): ...') before the "
        "release candidate.",
    }


async def _regenerate(s: Session, workspace: Workspace, project: Project) -> list[str]:
    from sdlc_forge.services import backend, frontend

    out = []
    for mod, label in ((backend, "backend"), (frontend, "frontend")):
        try:
            r = mod.generate(s, workspace, project, dry_run=False, force=False)
            out += r.get("updated", [])
        except SDLCError as exc:
            out.append(f"{label}: skipped ({exc})")
    return out


async def changelog(s: Session, workspace: Workspace, runner: Runner, project: Project, version: str) -> str:
    _tag, commits = await commits_since(workspace, runner, project)
    groups: dict[str, list[str]] = {}
    breaking: list[str] = []
    for c in commits:
        m = vcs.CONVENTIONAL.match(c["subject"])
        if not m:
            continue
        section = SECTIONS.get(m.group("type"))
        text = m.group("subject") + (f" ({m.group('scope')})" if m.group("scope") else "")
        if c["breaking"]:
            breaking.append(text)
        if section:
            groups.setdefault(section, []).append(text)
    fixed = s.scalars(
        select(Defect).where(
            Defect.project_id == project.id,
            Defect.status.in_(["fixed", "verified", "closed"]),
            Defect.fixed_in_version == version,
        )
    )
    for d in fixed:
        groups.setdefault("Fixed", []).append(f"{d.title} ({d.key})")
    date = datetime.now(UTC).strftime("%Y-%m-%d")
    lines = [f"## [{version}] - {date}", ""]
    if breaking:
        lines += ["### BREAKING CHANGES", *[f"- {b}" for b in breaking], ""]
    for section in ("Added", "Changed", "Fixed", "Removed"):
        if groups.get(section):
            lines += [f"### {section}", *[f"- {x}" for x in dict.fromkeys(groups[section])], ""]
    if len(lines) == 2:
        lines += ["- Maintenance release.", ""]
    return "\n".join(lines)


def _write_changelog(workspace: Workspace, project: Project, section: str, version: str) -> str:
    path = workspace.project_path(project.slug, "CHANGELOG.md")
    text = path.read_text(encoding="utf-8") if path.is_file() else "# Changelog\n\n## [Unreleased]\n"
    text = re.sub(rf"\n## \[{re.escape(version)}\].*?(?=\n## \[|\Z)", "\n", text, flags=re.S)
    if "## [Unreleased]" in text:
        text = text.replace("## [Unreleased]\n", "## [Unreleased]\n\n" + section, 1)
    else:
        text = text.rstrip() + "\n\n" + section
    workspace.write_text(path, re.sub(r"\n{3,}", "\n\n", text))
    return workspace.relative(path)


async def create(
    s: Session, workspace: Workspace, runner: Runner, project: Project, version: str | None
) -> dict[str, Any]:
    version = version or project.version
    parse(version)
    existing = s.scalar(select(Release).where(Release.project_id == project.id, Release.version == version))
    if existing is not None and existing.status in ("released", "yanked"):
        raise SDLCError(f"{version} is already {existing.status}; bump the version (version_bump)")
    section = await changelog(s, workspace, runner, project, version)
    r = existing or Release(project_id=project.id, version=version, status="draft")
    r.changelog = section
    if existing is None:
        s.add(r)
    s.flush()
    path = _write_changelog(workspace, project, section, version)
    return {**release_dict(r), "changelog_file": path}


async def candidate(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    version: str,
) -> dict[str, Any]:
    r = _get(s, project, version)
    if r.status in ("released", "yanked"):
        raise SDLCError(f"{version} is already {r.status}")
    r.candidate += 1
    tag = f"v{version}-rc.{r.candidate}"
    tagged = False
    if await _has_git(workspace, project):
        res = await vcs._git(
            runner, workspace.project_dir(project.slug), "tag", "-a", tag, "-m", f"Release candidate {tag}"
        )
        tagged = res.ok
    result = await dp.deploy(s, vault, workspace, runner, procs, project, env_name="staging", version=version)
    r.status = "candidate" if result["ok"] else "draft"
    r.artifacts = {**(r.artifacts or {}), "images": result["deployment"]["images"]}
    s.flush()
    return {"release": release_dict(r), "rc_tag": tag if tagged else None, "staging": result}


def approve(s: Session, project: Project, version: str, approver: str, notes: str) -> dict[str, Any]:
    r = _get(s, project, version)
    if r.status != "candidate":
        raise SDLCError(
            f"{version} is {r.status}; only a release candidate that is healthy on staging can be "
            "approved (release_candidate)"
        )
    if len(approver.strip()) < 3:
        raise SDLCError("approver must name the person who signed off (e.g. the client or product owner)")
    r.status = "approved"
    r.approved_by = approver.strip()
    r.approved_at = datetime.now(UTC)
    r.approval_notes = notes.strip() or None
    s.flush()
    return release_dict(r)


def notes(s: Session, workspace: Workspace, project: Project, version: str, audience: str) -> dict[str, Any]:
    r = _get(s, project, version)
    if audience == "client":
        done = list(
            s.scalars(
                select(UserStory)
                .where(UserStory.project_id == project.id, UserStory.status == "done")
                .order_by(UserStory.key)
            )
        )
        body = [
            f"# {project.name} {version}",
            "",
            f"Release date: {datetime.now(UTC).strftime('%d %B %Y')}",
            "",
            "## What's new",
        ]
        body += [f"- {st.title}" + (f": {st.i_want}" if st.i_want else "") for st in done] or [
            "- Improvements."
        ]
        fixed = [
            line[2:]
            for line in r.changelog.splitlines()
            if line.startswith("- ") and "### Fixed" in r.changelog
        ]
        if fixed:
            body += ["", "## Fixes and improvements", *[f"- {f}" for f in fixed[:20]]]
        body += ["", "## Support", "Contact your project team with any questions about this release."]
    else:
        body = [
            f"# {project.name} {version}: release notes (internal)",
            "",
            r.changelog,
            "",
            "## Images",
            *[
                f"- {k}: {v.get('image')} ({v.get('image_id')})"
                for k, v in (r.artifacts or {}).get("images", {}).items()
            ],
            "",
            f"Approved by: {r.approved_by or '_not yet_'}",
        ]
    path = workspace.project_path(project.slug, f"release/{version}/notes-{audience}.md")
    workspace.write_text(path, "\n".join(body) + "\n")
    if audience == "client" or not r.notes_path:
        r.notes_path = workspace.relative(path)
    s.flush()
    return {"file": workspace.relative(path), "audience": audience}


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def publish(
    s: Session,
    vault: Vault,
    workspace: Workspace,
    runner: Runner,
    procs: ProcessManager,
    project: Project,
    version: str,
) -> dict[str, Any]:
    r = _get(s, project, version)
    if r.status != "approved":
        raise SDLCError(f"{version} is {r.status}; it must be approved first (release_approve)")
    root = workspace.project_dir(project.slug)
    rel_dir = workspace.project_path(project.slug, f"release/{version}")
    rel_dir.mkdir(parents=True, exist_ok=True)
    if not r.notes_path:
        notes(s, workspace, project, version, "client")
    notes(s, workspace, project, version, "internal")
    for sbom in sorted((root / "sbom").glob("*.cdx.json")) if (root / "sbom").is_dir() else []:
        shutil.copy2(sbom, rel_dir / sbom.name)
    (rel_dir / "images.json").write_text(json.dumps((r.artifacts or {}).get("images", {}), indent=2), "utf-8")
    (rel_dir / "CHANGELOG.md").write_text(r.changelog, "utf-8")
    sums = [
        f"{_sha256(p)}  {p.name}" for p in sorted(rel_dir.iterdir()) if p.is_file() and p.name != "SHA256SUMS"
    ]
    (rel_dir / "SHA256SUMS").write_text("\n".join(sums) + "\n", "utf-8")
    prod = await dp.promote(s, vault, workspace, runner, procs, project, from_env="staging", to_env="prod")
    if not prod["ok"]:
        s.flush()
        return {
            "ok": False,
            "release": release_dict(r),
            "prod": prod,
            "note": "Production deploy failed and was rolled back; the release stays approved, not released.",
        }
    tag = f"v{version}"
    if await _has_git(workspace, project):
        res = await vcs._git(runner, root, "tag", "-a", tag, "-m", f"Release {version}")
        r.git_tag = tag if res.ok else None
    r.status = "released"
    r.released_at = datetime.now(UTC)
    r.artifacts = {
        **(r.artifacts or {}),
        "directory": workspace.relative(rel_dir),
        "files": sorted(p.name for p in rel_dir.iterdir()),
    }
    s.flush()
    return {
        "ok": True,
        "release": release_dict(r),
        "prod": {"url": prod.get("url"), "deployment": prod["deployment"]["id"]},
        "next_steps": [
            "git_push with tags=true to publish the tag (needs confirmation)",
            "Send release/<version>/notes-client.md to the client",
        ],
    }


def yank(s: Session, project: Project, version: str, reason: str) -> dict[str, Any]:
    r = _get(s, project, version)
    if r.status != "released":
        raise SDLCError("only a released version can be yanked")
    if len(reason.strip()) < 10:
        raise SDLCError("explain why the release is withdrawn (10+ characters)")
    r.status = "yanked"
    r.yank_reason = reason.strip()
    s.flush()
    return {
        **release_dict(r),
        "note": "The tag and images are kept; roll back prod with rollback if it runs this.",
    }


async def hotfix_start(
    workspace: Workspace, runner: Runner, project: Project, base_version: str
) -> dict[str, Any]:
    parse(base_version)
    root = vcs.repo_root(workspace, project)
    new = bump(base_version, "patch")
    branch = f"hotfix/{new}"
    res = await vcs._git(runner, root, "switch", "--create", branch, f"v{base_version}")
    if not res.ok:
        raise SDLCError(f"could not branch from v{base_version}: {(res.stderr or res.stdout).strip()[-300:]}")
    return {
        "branch": branch,
        "from_tag": f"v{base_version}",
        "next_version": new,
        "next_steps": [
            "fix, commit (fix: ...)",
            "version_bump kind=patch",
            "release_create",
            "release_candidate",
            "release_approve",
            "release_publish",
            f"hotfix_finish version={new} (merges the fix back into main)",
        ],
    }


async def hotfix_finish(
    workspace: Workspace, runner: Runner, project: Project, version: str, *, into: str | None = None
) -> dict[str, Any]:
    """Merge hotfix/<version> back into the main branch after v<version> was released, then delete it.

    On a merge conflict nothing changes: the merge is aborted and the conflicting files are reported."""
    parse(version)
    root = vcs.repo_root(workspace, project)
    branch = f"hotfix/{version}"

    async def git(*args: str) -> Any:
        return await vcs._git(runner, root, *args)

    if not (await git("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")).ok:
        raise SDLCError(f"no branch {branch}; hotfix_start creates it")
    if not (await git("rev-parse", "--verify", "--quiet", f"refs/tags/v{version}")).ok:
        raise SDLCError(
            f"v{version} is not tagged yet: release the hotfix first (release_create ... release_publish), "
            "then finish it"
        )
    if (await git("status", "--porcelain", "--untracked-files=no")).stdout.strip():
        raise SDLCError("the working tree has uncommitted changes; commit or stash them first")
    if into is None:
        for candidate in ("main", "master"):
            if (await git("rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}")).ok:
                into = candidate
                break
        if into is None:
            raise SDLCError("no main or master branch; pass into=<branch>")
    elif not (await git("rev-parse", "--verify", "--quiet", f"refs/heads/{into}")).ok:
        raise SDLCError(f"no branch {into}")
    start = (await git("rev-parse", "--abbrev-ref", "HEAD")).stdout.strip()
    res = await git("switch", into)
    if not res.ok:
        raise vcs._fail(res, f"switching to {into}")
    merge = await git(
        "merge", "--no-ff", "--no-edit", "-m", f"Merge {branch} (v{version}) into {into}", branch
    )
    if not merge.ok:
        conflicts = (await git("diff", "--name-only", "--diff-filter=U")).stdout.split()
        await git("merge", "--abort")
        if start and start != into:
            await git("switch", start)
        return {
            "ok": False,
            "merged": False,
            "conflicts": conflicts,
            "note": f"{into} is unchanged. Merge {branch} into {into} by hand, resolve the conflicts "
            "(usually VERSION and CHANGELOG.md), commit, then delete the branch.",
            "detail": (merge.stderr or merge.stdout).strip()[-400:],
        }
    head = (await git("rev-parse", "--short", "HEAD")).stdout.strip()
    deleted = (await git("branch", "-d", branch)).ok
    return {
        "ok": True,
        "merged": True,
        "into": into,
        "commit": head,
        "branch_deleted": deleted,
        "tag": f"v{version}",
    }


def list_releases(s: Session, project: Project) -> list[dict[str, Any]]:
    return [
        release_dict(r)
        for r in s.scalars(
            select(Release).where(Release.project_id == project.id).order_by(Release.created_at.desc())
        )
    ]
