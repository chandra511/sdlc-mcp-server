"""Normalised findings shared by quality and security scans: recording, de-duplication, triage, queries."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.db.models import Finding, Project, ScanRun, TestRun
from sdlc_forge.services.common import NotFoundError, to_dict

SEVERITIES = ("info", "low", "medium", "high", "critical")
RANK = {s: i for i, s in enumerate(SEVERITIES)}
SECURITY_CATEGORIES = {"sast", "dependencies", "secrets", "container", "headers", "dast"}


def norm_severity(value: str | None) -> str:
    v = (value or "").lower()
    aliases = {
        "error": "high",
        "warning": "medium",
        "moderate": "medium",
        "note": "low",
        "negligible": "info",
        "unknown": "medium",
        "none": "info",
    }
    v = aliases.get(v, v)
    return v if v in RANK else "medium"


def at_least(severity: str, threshold: str) -> bool:
    return RANK.get(severity, 0) >= RANK.get(threshold, RANK["high"])


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest()[:40]


def record_scan(
    s: Session,
    project: Project,
    *,
    category: str,
    tool: str,
    target: str,
    ok: bool,
    summary: dict[str, Any],
    findings: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Store a scan and reconcile its findings: new ones are added, missing ones are marked fixed."""
    now = datetime.now(UTC)
    run = ScanRun(project_id=project.id, category=category, tool=tool, target=target, ok=ok, summary=summary)
    s.add(run)
    out: dict[str, Any] = {"scan_id": None, "new": 0, "still_open": 0, "fixed": 0, "reopened": 0}
    if findings is not None:
        existing = {
            f.fingerprint: f
            for f in s.scalars(
                select(Finding).where(
                    Finding.project_id == project.id, Finding.tool == tool, Finding.scan_category == category
                )
            )
        }
        seen: set[str] = set()
        cat = "security" if category in SECURITY_CATEGORIES else "quality"
        for item in findings:
            fp = item.get("fingerprint") or fingerprint(
                tool,
                category,
                item.get("rule"),
                item.get("file"),
                item.get("package"),
                item.get("advisory"),
                item.get("title"),
            )
            if fp in seen:
                continue
            seen.add(fp)
            f = existing.get(fp)
            if f is None:
                f = Finding(
                    project_id=project.id,
                    category=cat,
                    scan_category=category,
                    tool=tool,
                    fingerprint=fp,
                    status="open",
                )
                s.add(f)
                out["new"] += 1
            elif f.status == "fixed":
                f.status = "open"
                out["reopened"] += 1
            else:
                out["still_open"] += 1 if f.status == "open" else 0
            f.rule = str(item.get("rule") or "unknown")[:120]
            f.severity = norm_severity(item.get("severity"))
            f.title = str(item.get("title") or f.rule)[:2000]
            f.file = item.get("file")
            f.line = item.get("line")
            f.package = item.get("package")
            f.version = item.get("version")
            f.fixed_version = item.get("fixed_version")
            f.advisory = item.get("advisory")
            f.last_seen_at = now
        for fp, f in existing.items():
            if fp not in seen and f.status == "open" and _same_target(f, target):
                f.status = "fixed"
                out["fixed"] += 1
    s.flush()
    out["scan_id"] = run.id
    return out


def _same_target(f: Finding, target: str) -> bool:
    if not target or target == "repo":
        return True
    return (f.file or "").startswith(f"{target}/") or (f.file is None and (f.package is not None))


def finding_dict(f: Finding) -> dict[str, Any]:
    d = to_dict(f)
    d.pop("fingerprint", None)
    return d


def list_findings(
    s: Session,
    project: Project,
    *,
    category: str | None,
    scan_category: str | None,
    status: str | None,
    min_severity: str | None,
    tool: str | None,
    limit: int,
) -> dict[str, Any]:
    stmt = select(Finding).where(Finding.project_id == project.id)
    if category:
        stmt = stmt.where(Finding.category == category)
    if scan_category:
        stmt = stmt.where(Finding.scan_category == scan_category)
    if status:
        stmt = stmt.where(Finding.status == status)
    if tool:
        stmt = stmt.where(Finding.tool == tool)
    rows = [f for f in s.scalars(stmt) if not min_severity or at_least(f.severity, min_severity)]
    rows.sort(key=lambda f: (-RANK.get(f.severity, 0), f.scan_category, f.file or "", f.line or 0))
    counts: dict[str, int] = {}
    for f in rows:
        counts[f.severity] = counts.get(f.severity, 0) + 1
    return {
        "total": len(rows),
        "by_severity": counts,
        "findings": [finding_dict(f) for f in rows[: max(1, min(limit, 500))]],
    }


def triage(s: Session, project: Project, finding_id: str, status: str, reason: str | None) -> dict[str, Any]:
    f = s.get(Finding, finding_id)
    if f is None or f.project_id != project.id:
        raise NotFoundError(f"finding {finding_id} not found in project {project.slug}")
    if status not in ("open", "accepted", "false_positive", "fixed"):
        raise SDLCError("status must be open, accepted, false_positive or fixed")
    if status in ("accepted", "false_positive") and (not reason or len(reason.strip()) < 10):
        raise SDLCError("accepting a risk or marking a false positive needs a reason (10+ characters)")
    f.status = status
    f.triage_reason = reason.strip() if reason else None
    s.flush()
    return finding_dict(f)


def latest_scan(s: Session, project: Project, category: str, target: str | None = None) -> ScanRun | None:
    stmt = select(ScanRun).where(ScanRun.project_id == project.id, ScanRun.category == category)
    if target:
        stmt = stmt.where(ScanRun.target == target)
    return s.scalar(stmt.order_by(ScanRun.created_at.desc(), ScanRun.id.desc()).limit(1))


def latest_test(s: Session, project: Project, kind: str) -> TestRun | None:
    return s.scalar(
        select(TestRun)
        .where(TestRun.project_id == project.id, TestRun.kind == kind)
        .order_by(TestRun.created_at.desc(), TestRun.id.desc())
        .limit(1)
    )


def open_findings(s: Session, project: Project, scan_category: str, threshold: str) -> list[Finding]:
    return [
        f
        for f in s.scalars(
            select(Finding).where(
                Finding.project_id == project.id,
                Finding.scan_category == scan_category,
                Finding.status == "open",
            )
        )
        if at_least(f.severity, threshold)
    ]
