"""Documentation, docs site, API reference, license report, training material and the client handover
package (Phase 8)."""

from __future__ import annotations

import hashlib
import json
import shutil
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import (
    ApiEndpoint,
    DataEntity,
    Defect,
    Finding,
    Project,
    Release,
    Requirement,
    ScanRun,
    Stakeholder,
    TestRun,
)
from sdlc_forge.services import api, containers, ops
from sdlc_forge.services import environments as envs
from sdlc_forge.services.common import to_dict
from sdlc_forge.services.projects import ensure_ignored
from sdlc_forge.services.testing import OPEN_DEFECT

DOC_KINDS = ("readme", "runbook", "user_manual", "onboarding", "contributing", "security_policy", "api")
DOC_PATHS = {
    "readme": "README.md",
    "runbook": "docs/runbook.md",
    "user_manual": "docs/user_manual.md",
    "onboarding": "docs/onboarding.md",
    "contributing": "CONTRIBUTING.md",
    "security_policy": "SECURITY.md",
}
# Copyleft families: strong ones oblige you to publish your source when you distribute; weak ones only for
# changes to the library itself. Either needs a decision before handing software to a client.
STRONG_COPYLEFT = ("AGPL", "GPL", "SSPL", "EUPL", "CC-BY-SA", "OSL")
WEAK_COPYLEFT = ("LGPL", "MPL", "EPL", "CDDL")
NEVER_PACKAGED = (".env", ".dump", ".key", ".pem")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def context(s: Session, workspace: Workspace, project: Project) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    env_rows = []
    for e in sorted(project.environments, key=lambda e: e.promotion_order):
        d = envs.env_dict(s, e)
        env_rows.append(
            {
                "name": e.name,
                "url": e.url
                or (
                    f"http://127.0.0.1:{containers.ENV_PORTS[e.name]}"
                    if e.name in containers.ENV_PORTS and e.name != "dev"
                    else None
                ),
                "protected": e.protected,
                "config_keys": sorted((d.get("config") or {}).get("values", {}) or {}),
                "secret_names": [x["name"] for x in d.get("secrets", [])],
                "flags": (d.get("config") or {}).get("flags", {}) or {},
            }
        )
    entities = [
        to_dict(x)
        for x in s.scalars(
            select(DataEntity).where(DataEntity.project_id == project.id).order_by(DataEntity.name)
        )
    ]
    endpoints = [
        to_dict(x)
        for x in s.scalars(
            select(ApiEndpoint)
            .where(ApiEndpoint.project_id == project.id)
            .order_by(ApiEndpoint.path, ApiEndpoint.method)
        )
    ]
    functional = [
        to_dict(x)
        for x in s.scalars(
            select(Requirement)
            .where(
                Requirement.project_id == project.id,
                Requirement.type == "functional",
                Requirement.status.in_(("approved", "implemented", "verified")),
            )
            .order_by(Requirement.key)
        )
    ]
    roles = sorted({r for e in endpoints for r in (e.get("roles") or [])})
    stack = dict(project.stack or {})
    return {
        "project": project,
        "generated_at": _now(),
        "envs": env_rows,
        "entities": entities,
        "endpoints": endpoints,
        "functional": functional,
        "roles": roles,
        "stakeholders": [
            to_dict(x)
            for x in s.scalars(
                select(Stakeholder).where(Stakeholder.project_id == project.id).order_by(Stakeholder.role)
            )
        ],
        "ops": ops.load(workspace, project),
        "slos": ops.slos(workspace, project),
        "has_backend": (root / "backend").is_dir(),
        "has_frontend": (root / "frontend").is_dir(),
        "has_helm": (root / "deploy" / "helm").is_dir(),
        "has_ci": (root / ".github" / "workflows").is_dir() or (root / ".gitlab-ci.yml").is_file(),
        "stack": stack,
        "db_name": containers.db_name(project),
        "ports": containers.ENV_PORTS,
    }


# ---- docs ---------------------------------------------------------------------------------------------------


def api_docs(s: Session, workspace: Workspace, project: Project) -> dict[str, Any]:
    """docs/api/openapi.json (the live spec exported by openapi_check if present, else the design) and a
    self-contained Redoc page docs/api/index.html."""
    live = workspace.project_path(project.slug, "docs/api/openapi.live.json")
    if live.is_file():
        spec, source = json.loads(live.read_text(encoding="utf-8")), "live application (openapi_check)"
    else:
        spec, source = api.build_openapi(s, project), "design"
    spec_path = workspace.project_path(project.slug, "docs/api/openapi.json")
    workspace.write_text(spec_path, json.dumps(spec, indent=2) + "\n")
    html = render(
        "docs/api_reference.html.j2", project=project, spec_json=json.dumps(spec).replace("</", "<\\/")
    )
    html_path = workspace.project_path(project.slug, "docs/api/index.html")
    workspace.write_text(html_path, html)
    return {
        "kind": "api",
        "files": [workspace.relative(spec_path), workspace.relative(html_path)],
        "source": source,
        "operations": sum(
            1
            for item in spec.get("paths", {}).values()
            for m in item
            if m in ("get", "post", "put", "patch", "delete")
        ),
    }


def docs_generate(s: Session, workspace: Workspace, project: Project, kinds: list[str]) -> dict[str, Any]:
    unknown = [k for k in kinds if k not in DOC_KINDS]
    if unknown:
        raise SDLCError(f"unknown doc kinds {unknown}; choose from {list(DOC_KINDS)}")
    ctx = context(s, workspace, project)
    written: list[dict[str, Any]] = []
    for kind in kinds or list(DOC_KINDS):
        if kind == "api":
            written.append(api_docs(s, workspace, project))
            continue
        rel = DOC_PATHS[kind]
        path = workspace.project_path(project.slug, rel)
        res = workspace.write_text(path, render(f"docs/{kind}.md.j2", **ctx))
        written.append({"kind": kind, "path": res.path, "changed": res.changed, "bytes": res.bytes})
    return {"written": written}


async def docs_site_build(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    """Build a static documentation site from docs/ with MkDocs Material into site/."""
    root = workspace.project_dir(project.slug)
    docs = root / "docs"
    if not docs.is_dir() or not any(docs.glob("*.md")):
        raise SDLCError("docs/ has no Markdown yet; run docs_generate first")
    index = docs / "index.md"
    marker = "<!-- generated from README.md by docs_site_build; write your own index.md to replace it -->"
    if not (docs / "README.md").is_file() and (
        not index.is_file() or index.read_text(encoding="utf-8").startswith(marker)
    ):
        readme = root / "README.md"
        body = readme.read_text(encoding="utf-8") if readme.is_file() else f"# {project.name}\n"
        # README links are relative to the repository root; the site is rooted at docs/
        workspace.write_text(index, f"{marker}\n" + body.replace("](docs/", "]("))
    config = {
        "site_name": f"{project.name} documentation",
        "docs_dir": "docs",
        "site_dir": "site",
        "theme": {"name": "material", "features": ["navigation.sections", "search.highlight"]},
        "markdown_extensions": [
            "tables",
            "admonition",
            {
                "pymdownx.superfences": {
                    "custom_fences": [
                        {
                            "name": "mermaid",
                            "class": "mermaid",
                            "format": "!!python/name:pymdownx.superfences.fence_code_format",
                        }
                    ]
                }
            },
        ],
        "exclude_docs": "api/openapi.live.json\n",
    }
    import yaml

    text = yaml.safe_dump(config, sort_keys=False, width=1000).replace(
        "'!!python/name:pymdownx.superfences.fence_code_format'",
        "!!python/name:pymdownx.superfences.fence_code_format",
    )
    workspace.write_text(root / "mkdocs.yml", "# Generated by SDLC Forge (docs_site_build)\n" + text)
    ensure_ignored(root)
    venv = root / ".sdlc" / "docs" / ".venv"
    py = Runner.venv_python(venv)
    if not py.is_file():
        res = await runner.run(["python", "-m", "venv", str(venv)], cwd=root, timeout=300)
        if not res.ok:
            raise SDLCError(f"could not create the docs virtualenv: {res.stderr.strip()[-300:]}")
        res = await runner.run(
            [
                str(py),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                "-q",
                "mkdocs-material>=9.5,<10",
            ],
            cwd=root,
            timeout=900,
        )
        if not res.ok:
            raise SDLCError(f"installing mkdocs-material failed: {(res.stderr or res.stdout).strip()[-300:]}")
    res = await runner.run(
        [str(py), "-m", "mkdocs", "build", "--clean"], cwd=root, timeout=600, env={"NO_MKDOCS_2_WARNING": "1"}
    )
    site = root / "site"
    return {
        "ok": res.ok and (site / "index.html").is_file(),
        "site": workspace.relative(site / "index.html") if site.is_dir() else None,
        "pages": len(list(site.rglob("*.html"))) if site.is_dir() else 0,
        "warnings": [ln.strip() for ln in (res.stderr or "").splitlines() if ln.startswith("WARNING")][:20],
        **({} if res.ok else {"error": (res.stderr or res.stdout).strip()[-500:]}),
    }


# ---- licenses -----------------------------------------------------------------------------------------------

_LICENSE_SCRIPT = """import importlib.metadata as md, json, sys
out = []
for d in md.distributions():
    m = d.metadata
    name = m.get("Name") or ""
    lic = m.get("License-Expression") or ""
    if not lic or len(lic) > 80:
        classifiers = [c.split("::")[-1].strip() for c in (m.get_all("Classifier") or []) if c.startswith("License ::")]
        lic = "; ".join(classifiers) or (m.get("License") or "")[:80]
    out.append({"package": name, "version": d.version, "license": lic.strip() or "UNKNOWN"})
json.dump(sorted(out, key=lambda r: r["package"].lower()), open(sys.argv[1], "w", encoding="utf-8"))
"""


def classify(license_text: str) -> str:
    up = license_text.upper().replace(" ", "-")
    if not license_text or license_text == "UNKNOWN":
        return "unknown"
    if any(w in up for w in WEAK_COPYLEFT):
        return "weak-copyleft"
    if "LESSER-GENERAL" in up or "LIBRARY-GENERAL" in up:
        return "weak-copyleft"
    if any(c in up for c in STRONG_COPYLEFT) or "GENERAL-PUBLIC" in up:
        return "strong-copyleft"
    return "permissive"


async def license_report(workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    rows: list[dict[str, Any]] = []
    py = Runner.venv_python(root / "backend" / ".venv")
    if py.is_file():
        script = workspace.project_path(project.slug, ".sdlc/scripts/licenses.py")
        workspace.write_text(script, _LICENSE_SCRIPT)
        out = workspace.project_path(project.slug, ".sdlc/scripts/licenses.json")
        res = await runner.run([str(py), str(script), str(out)], cwd=root / "backend", timeout=120)
        if res.ok and out.is_file():
            for r in json.loads(out.read_text(encoding="utf-8")):
                if r["package"].lower() in ("pip", "setuptools", "wheel") or r["package"] in (
                    project.slug,
                    f"{project.slug}-backend",
                ):
                    continue
                rows.append({"side": "backend", **r})
    lock = root / "frontend" / "package-lock.json"
    if lock.is_file():
        data = json.loads(lock.read_text(encoding="utf-8"))
        for path, pkg in sorted(data.get("packages", {}).items()):
            if not path.startswith("node_modules/") or pkg.get("dev") or "version" not in pkg:
                continue
            lic = pkg.get("license")
            rows.append(
                {
                    "side": "frontend",
                    "package": path.split("node_modules/")[-1],
                    "version": pkg["version"],
                    "license": lic if isinstance(lic, str) else "UNKNOWN",
                }
            )
    if not rows:
        raise SDLCError("no installed dependencies found; run backend_install / frontend_install first")
    for r in rows:
        r["class"] = classify(r["license"])
    by_class: dict[str, int] = {}
    for r in rows:
        by_class[r["class"]] = by_class.get(r["class"], 0) + 1
    flagged = [r for r in rows if r["class"] in ("strong-copyleft", "unknown")]
    path = workspace.project_path(project.slug, "docs/licenses.md")
    workspace.write_text(
        path,
        render(
            "docs/licenses.md.j2",
            project=project,
            rows=rows,
            by_class=by_class,
            flagged=flagged,
            generated_at=_now(),
        ),
    )
    return {
        "file": workspace.relative(path),
        "packages": len(rows),
        "by_class": by_class,
        "review_needed": [
            {k: r[k] for k in ("side", "package", "version", "license", "class")} for r in flagged
        ][:50],
        "note": "dev-only frontend packages are excluded (they are not shipped); weak copyleft is usually fine "
        "for unmodified use",
    }


# ---- training material -----------------------------------------------------------------------------------


def training_material(s: Session, workspace: Workspace, project: Project) -> dict[str, Any]:
    ctx = context(s, workspace, project)
    files = []
    for audience in ("end_users", "administrators", "support"):
        path = workspace.project_path(project.slug, f"docs/training/{audience}.md")
        workspace.write_text(path, render("docs/training.md.j2", audience=audience, **ctx))
        files.append(workspace.relative(path))
    return {"files": files}


# ---- handover package -------------------------------------------------------------------------------------


def _latest_runs(s: Session, project: Project) -> list[dict[str, Any]]:
    out = []
    for kind in ("backend", "frontend", "e2e", "smoke", "perf"):
        run = s.scalar(
            select(TestRun)
            .where(TestRun.project_id == project.id, TestRun.kind == kind)
            .order_by(TestRun.created_at.desc())
            .limit(1)
        )
        if run:
            out.append({k: v for k, v in to_dict(run).items() if k not in ("failures", "details")})
    return out


def _latest_scans(s: Session, project: Project) -> list[dict[str, Any]]:
    rows = s.scalars(
        select(ScanRun).where(ScanRun.project_id == project.id).order_by(ScanRun.created_at.desc())
    )
    seen, out = set(), []
    for r in rows:
        key = (r.category, r.target)
        if key in seen:
            continue
        seen.add(key)
        out.append(
            {
                "category": r.category,
                "tool": r.tool,
                "target": r.target,
                "ok": r.ok,
                "at": r.created_at.isoformat(),
                "summary": r.summary,
            }
        )
    return out


def _copy(src: Path, dst: Path) -> bool:
    if not src.is_file() or src.name.endswith(NEVER_PACKAGED) or src.name.startswith(".env"):
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    return True


def handover_package(
    s: Session, workspace: Workspace, project: Project, version: str | None
) -> dict[str, Any]:
    v = version or project.version
    rel = s.scalar(select(Release).where(Release.project_id == project.id, Release.version == v))
    root = workspace.project_dir(project.slug)
    ensure_ignored(root)
    out_dir = workspace.project_path(project.slug, f"handover/{v}")
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)
    # documentation is regenerated so the package matches the code and data being handed over
    docs_generate(s, workspace, project, list(DOC_KINDS))
    training_material(s, workspace, project)
    copied: list[str] = []
    missing: list[str] = []

    def take(src_rel: str, dst_rel: str, required: bool = False) -> None:
        if dst_rel in copied:
            return
        if _copy(root / src_rel, out_dir / dst_rel):
            copied.append(dst_rel)
        elif required:
            missing.append(src_rel)

    for kind, src_rel in DOC_PATHS.items():
        take(src_rel, f"docs/{Path(src_rel).name if kind != 'readme' else 'README.md'}", required=True)
    for name in ("openapi.json", "index.html"):
        take(f"docs/api/{name}", f"docs/api/{name}", required=True)
    docs_dir = root / "docs"
    for name in ("architecture/README.md", "licenses.md"):
        if not (docs_dir / name).is_file():
            missing.append(f"docs/{name}")
    if docs_dir.is_dir():
        for f in sorted(docs_dir.rglob("*")):
            rel_name = f.relative_to(docs_dir).as_posix()
            if not f.is_file() or rel_name in ("README.md", "index.md") or rel_name.endswith(".live.json"):
                continue
            if rel_name.startswith(("maintenance/", "exports/")):
                continue  # internal operational reports stay with the team
            take(f"docs/{rel_name}", f"docs/{rel_name}")
    take("CHANGELOG.md", "release/CHANGELOG.md")
    rel_dir = root / "release" / v
    if rel_dir.is_dir():
        for f in sorted(rel_dir.rglob("*")):
            if f.is_file():
                take(
                    str(f.relative_to(root)).replace("\\", "/"),
                    f"release/{f.relative_to(rel_dir).as_posix()}",
                )
    else:
        missing.append(f"release/{v}/ (release_publish)")
    for f in sorted((root / "sbom").glob("*.json")) if (root / "sbom").is_dir() else []:
        take(f"sbom/{f.name}", f"sbom/{f.name}")
    # compose files, monitoring config, Helm chart and env examples; _copy drops rendered env files (secrets)
    deploy_dir = root / "deploy"
    for f in sorted(deploy_dir.rglob("*")) if deploy_dir.is_dir() else []:
        rel_name = f.relative_to(root).as_posix()
        if f.is_file() and "/secrets/" not in f"/{rel_name}":  # rendered receiver secrets
            take(rel_name, rel_name)
    ctx = context(s, workspace, project)
    defects = [
        to_dict(d)
        for d in s.scalars(
            select(Defect).where(Defect.project_id == project.id, Defect.status.in_(OPEN_DEFECT))
        )
    ]
    findings = [
        to_dict(f)
        for f in s.scalars(select(Finding).where(Finding.project_id == project.id, Finding.status == "open"))
    ]
    hctx = {
        **ctx,
        "version": v,
        "release": to_dict(rel) if rel else None,
        "test_runs": _latest_runs(s, project),
        "scans": _latest_scans(s, project),
        "defects": defects,
        "findings": findings,
        "copied": copied,
        "missing": missing,
    }
    for name, tpl in (
        ("HANDOVER.md", "docs/handover.md.j2"),
        ("environment-checklist.md", "docs/env_checklist.md.j2"),
        ("known-issues.md", "docs/known_issues.md.j2"),
    ):
        workspace.write_text(out_dir / name, render(tpl, **hctx))
        copied.append(name)
    sums = []
    for f in sorted(p for p in out_dir.rglob("*") if p.is_file()):
        sums.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(out_dir).as_posix()}")
    workspace.write_text(out_dir / "SHA256SUMS", "\n".join(sums) + "\n")
    zip_path = workspace.project_path(project.slug, f"handover/{project.slug}-{v}-handover.zip")
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(p for p in out_dir.rglob("*") if p.is_file()):
            zf.write(f, f"{project.slug}-{v}/{f.relative_to(out_dir).as_posix()}")
    data = ops.load(workspace, project)
    data["handover"] = {
        "version": v,
        "zip": workspace.relative(zip_path),
        "at": _now(),
        "uat_signed_off": bool(rel and rel.approved_by),
        "missing": missing,
    }
    ops.save(workspace, project, data)
    return {
        "version": v,
        "folder": workspace.relative(out_dir),
        "zip": workspace.relative(zip_path),
        "bytes": zip_path.stat().st_size,
        "files": len(copied) + 1,
        "missing": missing,
        "uat_signed_off": bool(rel and rel.approved_by),
        "known_issues": {"defects": len(defects), "findings": len(findings)},
        "excluded": "env files with secrets, database dumps, keys and source virtualenvs are never packaged",
    }
