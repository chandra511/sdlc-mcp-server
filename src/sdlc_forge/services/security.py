"""Security scans: SAST (bandit), dependency audits (pip-audit, npm audit), secret scanning (built in),
SBOM (CycloneDX, built in), HTTP security headers (built in), container scanning (trivy, when installed)."""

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

# ---- SAST -----------------------------------------------------------------------------------------


async def sast(s: Session, workspace: Workspace, runner: Runner, project: Project) -> dict[str, Any]:
    q.targets(project, "backend")
    py = be._require_venv(workspace, project)
    res = await runner.run(
        [str(py), "-m", "bandit", "-r", "app", "-f", "json", "-q"],
        cwd=be.backend_dir(workspace, project),
        timeout=600,
    )
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        if "No module named bandit" in res.stderr:
            raise SDLCError(
                "bandit is not installed in the backend venv; run backend_install with upgrade=true "
                "(it is a dev dependency of newly generated backends)"
            ) from None
        return {"ok": False, "error": "bandit output was not JSON", **be._brief(res)}
    items = []
    for r in data.get("results", []):
        sev = r.get("issue_severity", "MEDIUM").lower()
        if r.get("issue_confidence") == "LOW" and sev != "high":
            sev = "low"
        items.append(
            {
                "rule": f"bandit:{r.get('test_id')}",
                "severity": sev,
                "title": f"{r.get('issue_text')} ({r.get('test_name')})",
                "file": q._rel(workspace, project, r.get("filename", ""), "backend"),
                "line": r.get("line_number"),
            }
        )
    blocking = [i for i in items if fnd.at_least(fnd.norm_severity(i["severity"]), "high")]
    rec = fnd.record_scan(
        s,
        project,
        category="sast",
        tool="bandit",
        target="backend",
        ok=not blocking,
        summary={
            "issues": len(items),
            "high_or_worse": len(blocking),
            "files_scanned": len(data.get("metrics", {})) - 1,
        },
        findings=items,
    )
    return {
        "ok": not blocking,
        "issues": len(items),
        "high_or_worse": len(blocking),
        **rec,
        "top": items[:20],
        "note": "Frontend code is covered by ESLint and the strict CSP; add eslint-plugin-security for SAST.",
    }


# ---- dependencies -----------------------------------------------------------------------------------


async def _pip_audit(
    workspace: Workspace, runner: Runner, project: Project
) -> tuple[bool, list[dict[str, Any]], Any]:
    py = be._require_venv(workspace, project)
    res = await runner.run(
        [str(py), "-m", "pip_audit", "-f", "json", "--progress-spinner", "off", "--skip-editable"],
        cwd=be.backend_dir(workspace, project),
        timeout=900,
    )
    text = res.stdout.strip()
    start = text.find("{")
    try:
        data = json.loads(text[start:]) if start >= 0 else {}
    except ValueError:
        data = {}
    if not data:
        if "No module named pip_audit" in res.stderr:
            raise SDLCError(
                "pip-audit is not installed in the backend venv; run backend_install with upgrade=true"
            )
        return False, [], res
    items = []
    for dep in data.get("dependencies", []):
        for v in dep.get("vulns", []):
            ids = [v.get("id"), *(v.get("aliases") or [])]
            cve = next((i for i in ids if i and i.startswith("CVE-")), v.get("id"))
            items.append(
                {
                    "rule": f"pip-audit:{v.get('id')}",
                    "severity": "high",
                    "title": (v.get("description") or v.get("id") or "")[:500],
                    "package": dep.get("name"),
                    "version": dep.get("version"),
                    "fixed_version": ", ".join(v.get("fix_versions") or []) or None,
                    "advisory": cve,
                    "file": "backend/pyproject.toml",
                }
            )
    return True, items, res


async def _npm_audit(
    workspace: Workspace, runner: Runner, project: Project
) -> tuple[bool, list[dict[str, Any]], Any]:
    if not (fe.frontend_dir(workspace, project) / "package-lock.json").is_file():
        raise SDLCError("frontend/package-lock.json is missing; run frontend_install first")
    res = await runner.run(["npm", "audit", "--json"], cwd=fe.frontend_dir(workspace, project), timeout=600)
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
        return False, [], res
    if "vulnerabilities" not in data:
        return False, [], res
    items = []
    for name, v in data["vulnerabilities"].items():
        advisories = [x for x in v.get("via", []) if isinstance(x, dict)]
        if not advisories:  # only vulnerable through another package; reported on that package
            continue
        for a in advisories:
            fix = v.get("fixAvailable")
            fix_text = (
                f"{fix.get('name')}@{fix.get('version')}"
                if isinstance(fix, dict)
                else ("available" if fix else None)
            )
            items.append(
                {
                    "rule": f"npm-audit:{a.get('source')}",
                    "severity": a.get("severity", v.get("severity")),
                    "title": a.get("title", name),
                    "package": name,
                    "version": v.get("range"),
                    "fixed_version": fix_text,
                    "advisory": a.get("url", "").rsplit("/", 1)[-1] or None,
                    "file": "frontend/package.json",
                }
            )
    return True, items, res


async def dependency_audit(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, target: str, threshold: str
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for t in q.targets(project, target):
        ran, items, res = (
            await _pip_audit(workspace, runner, project)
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
            tool="pip-audit" if t == "backend" else "npm-audit",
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
            py = be._require_venv(workspace, project)
            res = await runner.run(
                [
                    str(py),
                    "-m",
                    "pip",
                    "list",
                    "--format",
                    "json",
                    "--exclude-editable",
                    "--disable-pip-version-check",
                ],
                cwd=be.backend_dir(workspace, project),
                timeout=120,
            )
            for pkg in json.loads(res.stdout or "[]"):
                name, ver = pkg["name"], pkg["version"]
                comps.append(
                    {
                        "type": "library",
                        "name": name,
                        "version": ver,
                        "purl": f"pkg:pypi/{name.lower()}@{ver}",
                        "bom-ref": f"pypi:{name}@{ver}",
                    }
                )
        else:
            lock = fe.frontend_dir(workspace, project) / "package-lock.json"
            if not lock.is_file():
                out[t] = {"ok": False, "error": "package-lock.json missing; run frontend_install"}
                continue
            data = json.loads(lock.read_text(encoding="utf-8"))
            for path, pkg in sorted(data.get("packages", {}).items()):
                if not path.startswith("node_modules/") or "version" not in pkg:
                    continue
                name = path.split("node_modules/")[-1]
                ver = pkg["version"]
                purl_name = name.replace("@", "%40", 1) if name.startswith("@") else name
                comps.append(
                    {
                        "type": "library",
                        "name": name,
                        "version": ver,
                        "purl": f"pkg:npm/{purl_name}@{ver}",
                        "bom-ref": f"npm:{name}@{ver}",
                        "scope": "excluded" if pkg.get("dev") else "required",
                        **(
                            {"licenses": [{"license": {"id": pkg["license"]}}]}
                            if isinstance(pkg.get("license"), str)
                            else {}
                        ),
                    }
                )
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


async def container_scan(
    s: Session, workspace: Workspace, runner: Runner, project: Project, *, image: str, threshold: str
) -> dict[str, Any]:
    if not re.fullmatch(r"[\w./:@-]{1,200}", image):
        raise SDLCError("image must be a name like myapp-backend:1.2.0")
    if shutil.which("trivy") is None:
        raise SDLCError(
            "trivy is not installed (https://trivy.dev/latest/getting-started/installation/). "
            "Container scanning becomes part of the pipeline in Phase 6."
        )
    res = await runner.run(
        ["trivy", "image", "--format", "json", "--quiet", image],
        cwd=workspace.project_dir(project.slug),
        timeout=1800,
    )
    try:
        data = json.loads(res.stdout or "{}")
    except ValueError:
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
