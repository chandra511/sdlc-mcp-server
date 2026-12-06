"""Security scans: SAST (bandit), dependency audits (pip-audit, npm audit), secret scanning (built in),
SBOM (CycloneDX, built in), HTTP security headers (built in), container scanning (trivy: the installed binary,
otherwise its pinned image through Docker)."""

from __future__ import annotations

import json
import re
import shutil
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from sdlc_forge import __version__
from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.redact import _KV, _PATTERNS
from sdlc_forge.core.runner import Runner
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import Project
from sdlc_forge.services import backend as be
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import frontend as fe
from sdlc_forge.services import quality as q
from sdlc_forge.services import testing as tst
from sdlc_forge.services import toolparse

# ---- SAST -----------------------------------------------------------------------------------------


FRONTEND_SAST_CONFIG = "eslint.security.mjs"


async def sast(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    """SAST over every scaffolded side: the backend pack's tool (bandit, or ESLint with
    eslint-plugin-security for Node), and ESLint with eslint-plugin-security over the frontend. Each side is
    recorded as its own scan; high or critical issues block the testing -> staging gate."""
    sides = q.targets(project, "all")
    parts: dict[str, dict[str, Any]] = {}
    if "backend" in sides:
        parts["backend"] = await _sast_backend(s, workspace, runner, project)
    if "frontend" in sides:
        parts["frontend"] = await _sast_frontend(s, workspace, runner, project)
    if len(parts) == 1:
        return next(iter(parts.values()))
    return {
        "ok": all(p.get("ok") for p in parts.values()),
        "issues": sum(int(p.get("issues", 0)) for p in parts.values()),
        "high_or_worse": sum(int(p.get("high_or_worse", 0)) for p in parts.values()),
        **parts,
    }


def _sast_record(
    s: Session, project: Project, tool: str, target: str, items: list[dict[str, Any]]
) -> dict[str, Any]:
    blocking = [i for i in items if fnd.at_least(fnd.norm_severity(i["severity"]), "high")]
    rec = fnd.record_scan(
        s,
        project,
        category="sast",
        tool=tool,
        target=target,
        ok=not blocking,
        summary={
            "issues": len(items),
            "high_or_worse": len(blocking),
            "files_scanned": len({i.get("file") for i in items}),
        },
        findings=items,
    )
    return {
        "ok": not blocking,
        "issues": len(items),
        "high_or_worse": len(blocking),
        **rec,
        "top": items[:20],
    }


async def _sast_backend(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    tool = be.pack(project).sast_tool()
    res, parsed = await q._backend_tool(workspace, runner, project, tool)
    if parsed is None:
        if "No module named" in res.stderr or "Cannot find module" in res.stderr:
            raise SDLCError(
                f"{tool.tool} is not installed in the backend; run backend_install with upgrade=true "
                "(it is a dev dependency of newly generated backends)"
            )
        return {"ok": False, "error": f"{tool.tool} output could not be read", **be._brief(res)}
    return _sast_record(s, project, tool.tool, "backend", parsed)


async def _sast_frontend(
    s: Session, workspace: Workspace, runner: Runner, project: Project
) -> dict[str, Any]:
    folder = fe.frontend_dir(workspace, project)
    if not (folder / FRONTEND_SAST_CONFIG).is_file():
        return {
            "ok": True,
            "skipped": True,
            "note": f"frontend/{FRONTEND_SAST_CONFIG} is missing (the frontend predates frontend SAST): add "
            "eslint-plugin-security and that config, or regenerate with frontend_scaffold force=true",
        }
    eslint = q._node(workspace, project, "eslint/bin/eslint.js")
    if not (folder / "node_modules" / "eslint-plugin-security").is_dir():
        raise SDLCError(
            "eslint-plugin-security is not installed in the frontend; run frontend_install "
            "(it is a dev dependency of newly generated frontends)"
        )
    res = await runner.run(
        ["node", eslint, ".", "-c", FRONTEND_SAST_CONFIG, "-f", "json"], cwd=folder, timeout=600
    )
    parsed = toolparse.parse(
        "eslint-security-json",
        res.stdout,
        lambda path: q._rel(workspace, project, path, "frontend"),
        "frontend",
    )
    if parsed is None:
        return {"ok": False, "error": "eslint output could not be read", **be._brief(res)}
    return _sast_record(s, project, "eslint-security", "frontend", parsed)


# ---- dependencies -----------------------------------------------------------------------------------


async def _backend_audit(
    workspace: Workspace, runner: Runner, project: Project
) -> tuple[bool, list[dict[str, Any]], Any, str]:
    bp = be.pack(project)
    tool = bp.audit_tool()
    manifest = "backend/pyproject.toml" if bp.ecosystem == "pypi" else "backend/package.json"
    res = await be.run_command(workspace, runner, project, tool.command, timeout=tool.timeout)
    items = toolparse.parse(tool.format, res.stdout, lambda path: path, manifest)
    if items is None:
        if "No module named pip_audit" in res.stderr:
            raise SDLCError(
                "pip-audit is not installed in the backend venv; run backend_install with upgrade=true"
            )
        return False, [], res, tool.tool
    return True, items, res, tool.tool


async def _npm_audit(
    workspace: Workspace, runner: Runner, project: Project
) -> tuple[bool, list[dict[str, Any]], Any, str]:
    if not (fe.frontend_dir(workspace, project) / "package-lock.json").is_file():
        raise SDLCError("frontend/package-lock.json is missing; run frontend_install first")
    res = await runner.run(["npm", "audit", "--json"], cwd=fe.frontend_dir(workspace, project), timeout=600)
    items = toolparse.npm_audit_json(res.stdout, lambda path: path, "frontend/package.json")
    return (items is not None), items or [], res, "npm-audit"


async def dependency_audit(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, target: str, threshold: str
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t in q.targets(project, target):
        ran, items, res, tool_name = (
            await _backend_audit(workspace, runner, project)
            if t == "backend"
            else await _npm_audit(workspace, runner, project)
        )
        if not ran:
            out[t] = {"ok": False, "error": "audit did not produce results (network?)", **be._brief(res)}
            continue
        blocking = [i for i in items if fnd.at_least(fnd.norm_severity(i["severity"]), threshold)]
        rec = fnd.record_scan(
            s,
            project,
            category="dependencies",
            tool=tool_name,
            target=t,
            ok=not blocking,
            summary={"vulnerabilities": len(items), "blocking": len(blocking)},
            findings=items,
        )
        out[t] = {
            "ok": not blocking,
            "vulnerabilities": len(items),
            "blocking": len(blocking),
            "threshold": threshold,
            **rec,
            "top": sorted(items, key=lambda i: -fnd.RANK[fnd.norm_severity(i["severity"])])[:20],
        }
    return out


# ---- secrets --------------------------------------------------------------------------------------

_SKIP_DIRS = {
    ".git",
    ".venv",
    "venv",
    "node_modules",
    "dist",
    ".next",
    "build",
    "coverage",
    "playwright-report",
    "test-results",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".sdlc",
}
_SKIP_SUFFIX = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".db",
    ".sqlite",
    ".lock",
    ".zip",
    ".gz",
    ".pdf",
    ".map",
}
_ALLOW = re.compile(r"noqa: S10[56]|pragma: allowlist secret|sdlc-forge: allow-secret")
_PLACEHOLDER = re.compile(
    r"(?i)(change[-_ ]?me|example|placeholder|your[-_]|xxx+|<[^>]+>|\$\{|os\.environ|"
    r"getenv|settings\.|process\.env|\*\*\*)"
)
_ENV_FILE = re.compile(r"(^|/)\.env(\.[\w-]+)?$")
_CODE_SUFFIX = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
# Literal values that name a kind of field rather than hold a secret (e.g. an HTML input type).
_NOT_SECRET = {
    "password",
    "secret",
    "token",
    "new-password",
    "current-password",
    "text",
    "string",
    "hidden",
    "bearer",
    "access",
    "refresh",
    "password_hash",
    "hashed_password",
}


_URL_CREDS = re.compile(r"://([^:/\s@]+):([^@\s/]+)@")
# Keys that name a secret object rather than hold a secret value (Kubernetes/Helm conventions).
_SECRET_NAME_KEY = re.compile(r"(?i)(existing|tls)_?secret|secret_?(name|ref|keyref)|secrets?_?file")


def _benign_url_creds(pat: re.Pattern[str], line: str) -> bool:
    """URL credentials that are placeholders (${VAR}) or throwaway CI values (user == password, or very
    short)."""
    if "://" not in pat.pattern and "(?<=://)" not in pat.pattern:
        return False
    m = _URL_CREDS.search(line)
    if not m:
        return False
    user, password = m.group(1), m.group(2)
    return password.startswith(("$", "{", "%")) or password == user or len(password) <= 3


async def _ignored_by_git(runner: Runner, root: Path, rel_paths: list[str]) -> set[str]:
    if not (root / ".git").exists() or not rel_paths or runner.which("git") is None:
        return set()
    res = await runner.run(["git", "check-ignore", *rel_paths[:200]], cwd=root, timeout=60)
    return {line.strip().replace("\\", "/") for line in res.stdout.splitlines() if line.strip()}


async def secret_scan(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    root = workspace.project_dir(project.slug)
    files: list[Path] = []
    for p in root.rglob("*"):
        if any(part in _SKIP_DIRS for part in p.relative_to(root).parts) or not p.is_file():
            continue
        if p.suffix.lower() in _SKIP_SUFFIX or p.stat().st_size > 1_000_000:
            continue
        files.append(p)
    env_files = [
        p.relative_to(root).as_posix()
        for p in files
        if _ENV_FILE.search(p.relative_to(root).as_posix()) and not p.name.endswith(".example")
    ]
    ignored = await _ignored_by_git(runner, root, env_files)
    is_git = (root / ".git").exists()
    items: list[dict[str, Any]] = []
    for p in files:
        rel = p.relative_to(root).as_posix()
        if _ENV_FILE.search(rel) and not p.name.endswith(".example"):
            if is_git and rel not in ignored:
                items.append(
                    {
                        "rule": "secrets:env-file-not-ignored",
                        "severity": "high",
                        "file": rel,
                        "title": f"{rel} holds environment secrets but is not git-ignored",
                    }
                )
            continue  # gitignored local env files are where dev secrets belong
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        is_test = bool(re.search(r"(^|/)(tests?|e2e|__tests__|fixtures?)/|\.test\.|_test\.|test_", rel))
        for lineno, line in enumerate(text.splitlines(), 1):
            if _ALLOW.search(line) or len(line) > 2000:
                continue
            hits = [pat for pat in _PATTERNS if pat.search(line) and not _benign_url_creds(pat, line)]
            kv = _KV.search(line)
            if kv and (
                _PLACEHOLDER.search(kv.group(2))
                or len(kv.group(2)) < 8
                or re.fullmatch(r"[\w.]+\(.*", kv.group(2))
                or kv.group(2).startswith(("{", "[", 'f"'))
            ):
                kv = None
            if kv and (
                kv.group(2).strip("'\"").lower() in _NOT_SECRET or _SECRET_NAME_KEY.search(kv.group(1))
            ):
                kv = None
            # In code, a secret is a string literal; `token = response.access_token` is not.
            if kv and p.suffix in _CODE_SUFFIX and not kv.group(1).rstrip().endswith(("'", '"')):
                kv = None
            if not hits and not kv:
                continue
            rule = (
                "private-key"
                if hits and "PRIVATE" in hits[0].pattern
                else ("token" if hits else "hardcoded-credential")
            )
            items.append(
                {
                    "rule": f"secrets:{rule}",
                    "severity": "low" if is_test else "high",
                    "file": rel,
                    "line": lineno,
                    "title": f"Possible {rule.replace('-', ' ')} in {'test code' if is_test else 'source'}",
                }
            )
    blocking = [i for i in items if i["severity"] != "low"]
    rec = fnd.record_scan(
        s,
        project,
        category="secrets",
        tool="sdlc-forge-secrets",
        target="repo",
        ok=not blocking,
        summary={"files_scanned": len(files), "findings": len(items), "blocking": len(blocking)},
        findings=items,
    )
    return {
        "ok": not blocking,
        "files_scanned": len(files),
        "findings": len(items),
        "blocking": len(blocking),
        **rec,
        "top": items[:20],
        "note": "Matched text is never returned. Mark intended test values with "
        "'# pragma: allowlist secret'. "
        "For a full history scan, run gitleaks (part of the pre-commit config).",
    }


# ---- SBOM -------------------------------------------------------------------------------------------


def _cdx(component_name: str, version: str, components: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
            "tools": [{"vendor": "SDLC Forge", "name": "sdlc-forge", "version": __version__}],
            "component": {"type": "application", "name": component_name, "version": version},
        },
        "components": components,
    }


async def sbom(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t in q.targets(project, "all"):
        comps: list[dict[str, Any]] = []
        if t == "backend":
            bp = be.pack(project)
            be.require_runtime(workspace, project)
            packages = await bp.installed_packages(runner, be.backend_dir(workspace, project))
            if packages is None:
                out[t] = {"ok": False, "error": "could not list the installed backend packages"}
                continue
            ecosystem = bp.ecosystem
        else:
            lock = fe.frontend_dir(workspace, project) / "package-lock.json"
            if not lock.is_file():
                out[t] = {"ok": False, "error": "package-lock.json missing; run frontend_install"}
                continue
            packages = toolparse.npm_lock_packages(json.loads(lock.read_text(encoding="utf-8")))
            ecosystem = "npm"
        for pkg in packages:
            name, ver = pkg["name"], pkg["version"]
            comp: dict[str, Any] = {
                "type": "library",
                "name": name,
                "version": ver,
                "purl": toolparse.purl(ecosystem, name, ver),
                "bom-ref": f"{ecosystem}:{name}@{ver}",
            }
            if ecosystem == "npm":
                comp["scope"] = "excluded" if pkg.get("dev") else "required"
                if pkg.get("license"):
                    comp["licenses"] = [{"license": {"id": pkg["license"]}}]
            comps.append(comp)
        doc = _cdx(f"{project.slug}-{t}", project.version, comps)
        res_w = workspace.write_text(
            workspace.project_path(project.slug, f"sbom/{t}.cdx.json"), json.dumps(doc, indent=2)
        )
        fnd.record_scan(
            s,
            project,
            category="sbom",
            tool="sdlc-forge-sbom",
            target=t,
            ok=True,
            summary={"components": len(comps), "file": res_w.path},
            findings=None,
        )
        out[t] = {"ok": True, "file": res_w.path, "components": len(comps)}
    return out


# ---- HTTP security headers -----------------------------------------------------------------------------

_HEADER_RULES: list[tuple[str, Callable[[str], bool], str, str]] = [
    ("x-content-type-options", lambda v: v.lower() == "nosniff", "medium", "X-Content-Type-Options: nosniff"),
    ("referrer-policy", lambda v: bool(v), "low", "a Referrer-Policy"),
]


def headers_check(s: Session, project: Project, *, url: str, expect_html: bool) -> dict[str, Any]:
    url = tst._check_url(url)
    status, headers, body = tst._get(url)
    h = {k.lower(): v for k, v in headers.items()}
    items = []
    for name, ok, sev, label in _HEADER_RULES:
        if not ok(h.get(name, "")):
            items.append(
                {"rule": f"headers:{name}", "severity": sev, "title": f"Missing {label}", "file": url}
            )
    framing = "x-frame-options" in h or "frame-ancestors" in h.get("content-security-policy", "")
    if not framing:
        items.append(
            {
                "rule": "headers:clickjacking",
                "severity": "medium",
                "file": url,
                "title": "No X-Frame-Options or CSP frame-ancestors (clickjacking)",
            }
        )
    is_html = (
        expect_html or "text/html" in h.get("content-type", "") or body[:15].lower().startswith(b"<!doctype")
    )
    if is_html and "content-security-policy" not in h:
        items.append(
            {
                "rule": "headers:csp",
                "severity": "medium",
                "file": url,
                "title": "No Content-Security-Policy on an HTML page",
            }
        )
    local = re.match(r"^https?://(127\.0\.0\.1|localhost|\[::1\])", url)
    if url.startswith("https://") and "strict-transport-security" not in h:
        items.append({"rule": "headers:hsts", "severity": "medium", "file": url, "title": "No HSTS on HTTPS"})
    if not url.startswith("https://") and not local:
        items.append(
            {
                "rule": "headers:tls",
                "severity": "high",
                "file": url,
                "title": "Served over plain HTTP on a non-local host",
            }
        )
    server = h.get("server", "")
    if re.search(r"\d+\.\d+", server) or "x-powered-by" in h:
        items.append(
            {
                "rule": "headers:banner",
                "severity": "low",
                "file": url,
                "title": f"Server version disclosed ({server or h.get('x-powered-by')})",
            }
        )
    for cookie in [v for k, v in headers.items() if k.lower() == "set-cookie"]:
        flags = cookie.lower()
        if "httponly" not in flags or ("secure" not in flags and not local) or "samesite" not in flags:
            items.append(
                {
                    "rule": "headers:cookie-flags",
                    "severity": "medium",
                    "file": url,
                    "title": f"Cookie {cookie.split('=', 1)[0]} lacks HttpOnly/Secure/SameSite",
                }
            )
    blocking = [i for i in items if fnd.at_least(i["severity"], "high")]
    rec = fnd.record_scan(
        s,
        project,
        category="headers",
        tool="sdlc-forge-headers",
        target=url[:32],
        ok=not blocking,
        summary={"status": status, "issues": len(items)},
        findings=items,
    )
    return {
        "ok": not blocking,
        "status": status,
        "issues": items,
        **rec,
        "present": {
            k: h[k]
            for k in sorted(h)
            if k
            in (
                "content-security-policy",
                "strict-transport-security",
                "x-content-type-options",
                "x-frame-options",
                "referrer-policy",
            )
        },
    }


# ---- containers ---------------------------------------------------------------------------------------


def trivy_command(args: list[str], out_dir: Path, out_name: str) -> list[str]:
    """trivy ``args`` writing its report to ``out_dir/out_name``: the installed binary, or the same pinned
    image the generated CI pipelines use, run through Docker with the Docker socket (so it scans images on
    this machine), a cache volume for its vulnerability database and ``out_dir`` mounted for the report.
    The report goes to a file because it is often larger than the runner keeps of a command's output."""
    if shutil.which("trivy"):
        return ["trivy", *args, "--output", str(out_dir / out_name)]
    if shutil.which("docker"):
        from sdlc_forge.services.cicd import TRIVY_IMAGE

        return [
            "docker",
            "run",
            "--rm",
            "-v",
            "/var/run/docker.sock:/var/run/docker.sock",
            "-v",
            "sdlc-forge-trivy-cache:/root/.cache",
            "-v",
            f"{out_dir}:/out",
            TRIVY_IMAGE,
            *args,
            "--output",
            f"/out/{out_name}",
        ]
    raise SDLCError(
        "container scanning needs trivy (https://trivy.dev/latest/getting-started/installation/) or Docker "
        "(to run its image)"
    )


async def container_scan(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, image: str, threshold: str
) -> dict[str, Any]:
    if not re.fullmatch(r"[\w./:@-]{1,200}", image):
        raise SDLCError("image must be a name like myapp-backend:1.2.0")
    out_dir = workspace.project_path(project.slug, ".sdlc/tmp")
    out_dir.mkdir(parents=True, exist_ok=True)
    report = out_dir / f"trivy-{uuid.uuid4().hex[:12]}.json"
    try:
        res = await runner.run(
            trivy_command(["image", "--format", "json", "--quiet", image], out_dir, report.name),
            cwd=workspace.project_dir(project.slug),
            timeout=1800,
        )
        try:
            data = json.loads(report.read_text(encoding="utf-8")) if res.ok and report.is_file() else None
        except ValueError:
            data = None
    finally:
        report.unlink(missing_ok=True)
    if not isinstance(data, dict):
        return {"ok": False, **be._brief(res)}
    items = []
    for result in data.get("Results", []):
        for v in result.get("Vulnerabilities") or []:
            items.append(
                {
                    "rule": f"trivy:{v.get('VulnerabilityID')}",
                    "severity": v.get("Severity", "medium"),
                    "title": v.get("Title") or v.get("VulnerabilityID"),
                    "package": v.get("PkgName"),
                    "version": v.get("InstalledVersion"),
                    "fixed_version": v.get("FixedVersion"),
                    "advisory": v.get("VulnerabilityID"),
                    "file": f"image:{image}",
                }
            )
    blocking = [i for i in items if fnd.at_least(fnd.norm_severity(i["severity"]), threshold)]
    rec = fnd.record_scan(
        s,
        project,
        category="container",
        tool="trivy",
        target=image[:32],
        ok=not blocking,
        summary={"vulnerabilities": len(items), "blocking": len(blocking)},
        findings=items,
    )
    return {
        "ok": not blocking,
        "vulnerabilities": len(items),
        "blocking": len(blocking),
        **rec,
        "top": items[:20],
    }
