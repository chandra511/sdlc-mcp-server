"""Parsers for the output of the quality and security tools SDLC Forge runs (ruff, ESLint, mypy, tsc, bandit,
pip-audit, npm audit, outdated-package lists). A backend pack names the format of each tool it runs
(packs.base.ToolRun.format); the frontend uses the same parsers. Every parser returns normalised finding
dicts ({rule, severity, title, file, line, ...}), or None when the output could not be read."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

Rel = Callable[[str], str]
"""Turns a path printed by a tool into a project-relative path."""

_MYPY = re.compile(
    r"^(?P<file>[^:\n]+\.py):(?P<line>\d+):(?:\d+:)? (?P<sev>error|note): "
    r"(?P<msg>.+?)(?:  \[(?P<code>[\w-]+)\])?$",
    re.M,
)
_TSC = re.compile(r"^(?P<file>[^(\n]+)\((?P<line>\d+),\d+\): error (?P<code>TS\d+): (?P<msg>.+)$", re.M)


def _json(text: str, default: Any) -> Any:
    try:
        return json.loads(text or json.dumps(default))
    except ValueError:
        return None


def ruff_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    data = _json(stdout, [])
    if data is None:
        return None
    items = []
    for x in data:
        code = x.get("code") or "syntax"
        sev = (
            "high"
            if code.startswith(("F", "E9")) or code == "syntax"
            else ("medium" if code.startswith(("S", "B")) else "low")
        )
        items.append(
            {
                "rule": f"ruff:{code}",
                "severity": sev,
                "title": x.get("message", ""),
                "file": rel(x.get("filename", "")),
                "line": (x.get("location") or {}).get("row"),
            }
        )
    return items


def eslint_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    data = _json(stdout, [])
    if data is None:
        return None
    items = []
    for file in data:
        for m in file.get("messages", []):
            items.append(
                {
                    "rule": f"eslint:{m.get('ruleId') or 'parse'}",
                    "severity": "high" if m.get("severity") == 2 else "low",
                    "title": m.get("message", ""),
                    "file": rel(file.get("filePath", "")),
                    "line": m.get("line"),
                }
            )
    return items


def mypy_text(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    return [
        {
            "rule": f"mypy:{m.group('code') or 'error'}",
            "severity": "high",
            "title": m.group("msg"),
            "file": rel(m.group("file")),
            "line": int(m.group("line")),
        }
        for m in _MYPY.finditer(stdout)
        if m.group("sev") == "error"
    ]


def tsc_text(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    return [
        {
            "rule": f"tsc:{m.group('code')}",
            "severity": "high",
            "title": m.group("msg"),
            "file": rel(m.group("file")),
            "line": int(m.group("line")),
        }
        for m in _TSC.finditer(stdout)
    ]


def bandit_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    data = _json(stdout, {})
    if data is None:
        return None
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
                "file": rel(r.get("filename", "")),
                "line": r.get("line_number"),
            }
        )
    return items


def eslint_security_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    """ESLint run with eslint-plugin-security as the SAST tool: every reported rule is a finding; rules
    configured as errors are high."""
    data = _json(stdout, [])
    if data is None:
        return None
    return [
        {
            "rule": f"eslint:{m.get('ruleId') or 'parse'}",
            "severity": "high" if m.get("severity") == 2 else "medium",
            "title": m.get("message", ""),
            "file": rel(file.get("filePath", "")),
            "line": m.get("line"),
        }
        for file in data
        for m in file.get("messages", [])
    ]


def pip_audit_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    text = stdout.strip()
    start = text.find("{")
    data = _json(text[start:], {}) if start >= 0 else None
    if not data:
        return None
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
                    "file": manifest,
                }
            )
    return items


def npm_audit_json(stdout: str, rel: Rel, manifest: str) -> list[dict[str, Any]] | None:
    data = _json(stdout, {})
    if not isinstance(data, dict) or "vulnerabilities" not in data:
        return None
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
                    "file": manifest,
                }
            )
    return items


PARSERS: dict[str, Callable[[str, Rel, str], list[dict[str, Any]] | None]] = {
    "ruff-json": ruff_json,
    "eslint-json": eslint_json,
    "eslint-security-json": eslint_security_json,
    "mypy-text": mypy_text,
    "tsc-text": tsc_text,
    "bandit-json": bandit_json,
    "pip-audit-json": pip_audit_json,
    "npm-audit-json": npm_audit_json,
}


def parse(fmt: str, stdout: str, rel: Rel, manifest: str = "") -> list[dict[str, Any]] | None:
    return PARSERS[fmt](stdout, rel, manifest)


def semver_kind(old: str, new: str) -> str:
    a, b = old.split("."), new.split(".")
    if a[:1] != b[:1]:
        return "major"
    if a[:2] != b[:2]:
        return "minor"
    return "patch"


def parse_outdated(ecosystem: str, stdout: str) -> list[dict[str, Any]] | None:
    """`pip list --outdated --format json` (pypi) or `npm outdated --json` (npm)."""
    data = _json(stdout, [] if ecosystem == "pypi" else {})
    if data is None:
        return None
    if ecosystem == "pypi":
        return [
            {
                "package": r["name"],
                "current": r["version"],
                "latest": r["latest_version"],
                "kind": semver_kind(r["version"], r["latest_version"]),
            }
            for r in data
            if r["name"].lower() not in ("pip", "setuptools", "wheel")
        ]
    return [
        {
            "package": name,
            "current": v.get("current"),
            "wanted": v.get("wanted"),
            "latest": v.get("latest"),
            "kind": semver_kind(v.get("current") or "0", v.get("latest") or "0"),
        }
        for name, v in sorted(data.items())
    ]


def purl(ecosystem: str, name: str, version: str) -> str:
    if ecosystem == "npm":
        purl_name = name.replace("@", "%40", 1) if name.startswith("@") else name
        return f"pkg:npm/{purl_name}@{version}"
    return f"pkg:pypi/{name.lower()}@{version}"


def npm_lock_packages(lock: dict[str, Any]) -> list[dict[str, Any]]:
    """Installed packages from a package-lock.json (v2/v3)."""
    out = []
    for path, pkg in sorted(lock.get("packages", {}).items()):
        if not path.startswith("node_modules/") or "version" not in pkg:
            continue
        lic = pkg.get("license")
        out.append(
            {
                "name": path.split("node_modules/")[-1],
                "version": pkg["version"],
                "dev": bool(pkg.get("dev")),
                "license": lic if isinstance(lic, str) else None,
            }
        )
    return out
