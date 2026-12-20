"""Gate rules backed by recorded evidence (test runs, scans, defects, migrations, deployments, releases,
operations): implementation -> testing through release -> maintenance."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.db.models import Defect, Project, Sprint, UserStory
from sdlc_forge.services import findings as fnd

# Set by the app at start-up (policy values and the workspace root).
POLICY: dict[str, Any] = {"coverage_min": 80, "block_on_severity": "high", "workspace_root": None}


# Per-project overrides (``.sdlc/policy.json``, set with policy_set) and their defaults.
PROJECT_POLICY_DEFAULTS: dict[str, Any] = {
    "coverage_min": None,  # None: the server policy
    "block_on_severity": None,
    "monitored_env": "prod",
    "require_backups": True,
    "require_dr_drill": True,
    "dr_drill_max_age_days": 30,
    "require_handover": True,
    "require_dast": True,
    "require_phase_order": True,
}


def configure(**values: Any) -> None:
    POLICY.update(values)


def _project_file(p: Project, rel: str) -> Path | None:
    root = POLICY.get("workspace_root")
    return None if root is None else Path(root) / p.slug / rel


def project_policy(p: Project) -> dict[str, Any]:
    """Effective policy for a project: server policy, then the project's own overrides."""
    out = {**PROJECT_POLICY_DEFAULTS}
    path = _project_file(p, ".sdlc/policy.json")
    if path is not None and path.is_file():
        out.update({k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items() if k in out})
    for key in ("coverage_min", "block_on_severity"):
        if out[key] is None:
            out[key] = POLICY[key]
    return out


def _ops(p: Project) -> dict[str, Any]:
    path = _project_file(p, ".sdlc/ops.json")
    if path is None or not path.is_file():
        return {}
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _surfaces(p: Project) -> list[str]:
    stack = p.stack or {}
    return [t for t in ("backend", "frontend") if (stack.get(t) or {}).get("scaffolded")]


def _run_ev(run: Any) -> dict[str, Any]:
    return {
        "ok": run.ok,
        "passed": run.passed,
        "failed": run.failed + run.errors,
        "total": run.total,
        "coverage": run.coverage,
        "at": run.created_at.isoformat(),
    }


# ---- implementation -> testing ------------------------------------------------------------------


def stories_done(s: Session, p: Project) -> tuple[bool, Any]:
    active = {
        sp.id for sp in s.scalars(select(Sprint).where(Sprint.project_id == p.id, Sprint.status == "active"))
    }
    unfinished = sorted(
        st.key
        for st in s.scalars(select(UserStory).where(UserStory.project_id == p.id))
        if st.status != "done" and (st.priority == "must" or st.sprint_id in active)
    )
    return not unfinished, {"unfinished": unfinished}


def _scans_ok(s: Session, p: Project, category: str) -> tuple[bool, Any]:
    surfaces = _surfaces(p)
    if not surfaces:
        return False, {"detail": "no backend or frontend yet"}
    ok = True
    evidence: dict[str, Any] = {}
    for t in surfaces:
        run = fnd.latest_scan(s, p, category, t)
        if run is None:
            ok, evidence[t] = False, "never run"
        else:
            ok = ok and run.ok
            evidence[t] = {"ok": run.ok, "at": run.created_at.isoformat(), **run.summary}
    return ok, evidence


def lint_clean(s: Session, p: Project) -> tuple[bool, Any]:
    return _scans_ok(s, p, "lint")


def typecheck_clean(s: Session, p: Project) -> tuple[bool, Any]:
    return _scans_ok(s, p, "typecheck")


# Every backend generator stubs a custom (non-CRUD) endpoint with a line that refuses the request with
# 501 and this message; once that line is gone the endpoint does something, comment or not.
STUB_MARKER = "Not implemented yet: "
_SOURCE_SUFFIXES = (".py", ".ts", ".js")
_SKIP_DIRS = {".venv", "node_modules", "dist", "build", "__pycache__", "migrations", "tests"}


def endpoints_implemented(s: Session, p: Project) -> tuple[bool, Any]:
    """No designed endpoint is still the generated stub that answers 501 "Not implemented yet"."""
    backend = _project_file(p, "backend")
    if backend is None or not backend.is_dir():
        return True, {"detail": "no backend yet"}
    stubs: list[str] = []
    for f in sorted(backend.rglob("*")):
        if f.suffix not in _SOURCE_SUFFIXES or _SKIP_DIRS & set(f.relative_to(backend).parts):
            continue
        try:
            lines = f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        stubs += [
            f"{f.relative_to(backend).as_posix()}:{n}"
            for n, line in enumerate(lines, 1)
            if STUB_MARKER in line
        ]
    return not stubs, {"stubbed_endpoints": len(stubs), "where": stubs[:20]}


def unit_tests_green(s: Session, p: Project) -> tuple[bool, Any]:
    surfaces = _surfaces(p)
    if not surfaces:
        return False, {"detail": "no backend or frontend yet"}
    ok = True
    evidence: dict[str, Any] = {}
    for kind in surfaces:
        run = fnd.latest_test(s, p, kind)
        if run is None:
            ok, evidence[kind] = False, "never run"
        else:
            ok = ok and run.ok
            evidence[kind] = _run_ev(run)
    return ok, evidence


def coverage(s: Session, p: Project) -> tuple[bool, Any]:
    minimum = project_policy(p)["coverage_min"]
    run = fnd.latest_test(s, p, "backend")
    if run is None or run.coverage is None:
        return False, {"detail": "no backend test run with coverage yet", "minimum": minimum}
    return run.coverage >= minimum, {"coverage": run.coverage, "minimum": minimum}


def no_blocking_defects(s: Session, p: Project) -> tuple[bool, Any]:
    rows = s.scalars(
        select(Defect).where(
            Defect.project_id == p.id,
            Defect.severity.in_(["S1", "S2"]),
            Defect.status.in_(["open", "in_progress", "fixed"]),
        )
    ).all()
    return not rows, {"open_s1_s2": [f"{d.key} {d.severity} {d.title}" for d in rows]}


# ---- testing -> staging ---------------------------------------------------------------------------


def api_tests_green(s: Session, p: Project) -> tuple[bool, Any]:
    if "backend" not in _surfaces(p):
        return False, {"detail": "no backend yet"}
    run = fnd.latest_test(s, p, "backend")
    return (False, "never run") if run is None else (run.ok, _run_ev(run))


def e2e_green(s: Session, p: Project) -> tuple[bool, Any]:
    if "frontend" not in _surfaces(p):
        return True, {"detail": "no frontend: not applicable"}
    run = fnd.latest_test(s, p, "e2e")
    return (False, "never run") if run is None else (run.ok, _run_ev(run))


def dependencies_clean(s: Session, p: Project) -> tuple[bool, Any]:
    threshold = project_policy(p)["block_on_severity"]
    ok = True
    evidence: dict[str, Any] = {}
    for t in _surfaces(p):
        run = fnd.latest_scan(s, p, "dependencies", t)
        if run is None:
            ok, evidence[t] = False, "never run"
        else:
            evidence[t] = {"at": run.created_at.isoformat(), **run.summary}
    blocking = fnd.open_findings(s, p, "dependencies", threshold)
    evidence["threshold"] = threshold
    evidence["open_blocking"] = [
        f"{f.severity} {f.package}@{f.version} {f.advisory or ''}".strip() for f in blocking[:20]
    ]
    return ok and bool(_surfaces(p)) and not blocking, evidence


def _security_clean(s: Session, p: Project, category: str, threshold: str) -> tuple[bool, Any]:
    run = fnd.latest_scan(s, p, category)
    if run is None:
        return False, {"detail": "never run"}
    blocking = fnd.open_findings(s, p, category, threshold)
    return not blocking, {
        "last_run": run.created_at.isoformat(),
        "threshold": threshold,
        "open_blocking": [
            f"{f.severity} {f.file or ''}:{f.line or ''} {f.title[:120]}" for f in blocking[:20]
        ],
    }


def sast_clean(s: Session, p: Project) -> tuple[bool, Any]:
    return _security_clean(s, p, "sast", "high")


def secrets_clean(s: Session, p: Project) -> tuple[bool, Any]:
    return _security_clean(s, p, "secrets", "medium")


def migrations_reviewed(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.services import packs

    root = POLICY.get("workspace_root")
    if "backend" not in _surfaces(p) or root is None:
        return True, {"detail": "no backend: not applicable"}
    pack = packs.backend_pack(p)
    files = pack.migration_files(Path(root) / p.slug / "backend")
    if not files:
        return True, {"detail": "no migrations yet"}
    acknowledged = set(((p.stack or {}).get("backend") or {}).get("acknowledged_migrations") or [])
    risky = []
    for f in files:
        r = pack.review_file(f)
        if r["destructive"] and r["revision"] not in acknowledged:
            risky.append(
                f"{f.name}: " + "; ".join(x["message"] for x in r["findings"] if x["severity"] == "error")
            )
    return not risky, {
        "unconfirmed_destructive": risky,
        "acknowledged": sorted(acknowledged),
        "how_to_fix": "Apply destructive migrations with db_migrate (it asks for confirmation) or "
        "change them; confirmed ones count as reviewed.",
    }


# ---- staging -> release ---------------------------------------------------------------------------------


def _env_deployment(s: Session, p: Project, env_name: str) -> Any:
    from sdlc_forge.db.models import Deployment, Environment

    env = s.scalar(select(Environment).where(Environment.project_id == p.id, Environment.name == env_name))
    if env is None:
        return None, None
    dep = s.scalar(
        select(Deployment)
        .where(Deployment.environment_id == env.id)
        .order_by(Deployment.created_at.desc())
        .limit(1)
    )
    return env, dep


def staging_healthy(s: Session, p: Project) -> tuple[bool, Any]:
    _, dep = _env_deployment(s, p, "staging")
    if dep is None:
        return False, {"detail": "nothing deployed to staging yet"}
    return dep.status == "healthy", {
        "version": dep.version,
        "status": dep.status,
        "at": dep.created_at.isoformat(),
    }


def smoke_after_deploy(s: Session, p: Project) -> tuple[bool, Any]:
    _, dep = _env_deployment(s, p, "staging")
    run = fnd.latest_test(s, p, "smoke")
    if dep is None or run is None:
        return False, {"detail": "needs a staging deployment followed by a smoke test"}
    fresh = run.created_at >= dep.created_at
    return run.ok and fresh, {
        "smoke_ok": run.ok,
        "after_latest_deploy": fresh,
        "at": run.created_at.isoformat(),
    }


def performance_target(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.db.models import Requirement

    perf_nfrs = [
        r.key
        for r in s.scalars(
            select(Requirement).where(
                Requirement.project_id == p.id,
                Requirement.type == "non_functional",
                Requirement.nfr_category == "performance",
                Requirement.status != "rejected",
            )
        )
    ]
    if not perf_nfrs:
        return True, {"detail": "no performance requirement: not applicable"}
    run = fnd.latest_test(s, p, "perf")
    if run is None:
        return False, {"requirements": perf_nfrs, "detail": "no load test yet (perf_test)"}
    return run.ok, {"requirements": perf_nfrs, **(run.details.get("metrics") or {})}


def _current_release(s: Session, p: Project) -> Any:
    from sdlc_forge.db.models import Release

    return s.scalar(select(Release).where(Release.project_id == p.id, Release.version == p.version))


def uat_approved(s: Session, p: Project) -> tuple[bool, Any]:
    r = _current_release(s, p)
    if r is None:
        return False, {"detail": f"no release record for {p.version} (release_create)"}
    return r.approved_by is not None, {"version": r.version, "status": r.status, "approved_by": r.approved_by}


def release_documented(s: Session, p: Project) -> tuple[bool, Any]:
    r = _current_release(s, p)
    if r is None:
        return False, {"detail": f"no release record for {p.version}"}
    return bool(r.changelog.strip()) and bool(r.notes_path), {
        "changelog": bool(r.changelog.strip()),
        "notes": r.notes_path,
    }


# ---- release -> maintenance -------------------------------------------------------------------------


def dast_clean(s: Session, p: Project) -> tuple[bool, Any]:
    if not project_policy(p)["require_dast"]:
        return True, {"detail": "not required by the project policy"}
    ok, evidence = _security_clean(s, p, "dast", "high")
    if evidence.get("detail") == "never run":
        evidence["detail"] = "no DAST scan yet (dast_scan against staging)"
    return ok, evidence


def released_and_live(s: Session, p: Project) -> tuple[bool, Any]:
    r = _current_release(s, p)
    _, dep = _env_deployment(s, p, "prod")
    ok = r is not None and r.status == "released" and dep is not None and dep.status == "healthy"
    return ok, {
        "release": None if r is None else r.status,
        "prod": None if dep is None else {"version": dep.version, "status": dep.status},
    }


def handover_ready(s: Session, p: Project) -> tuple[bool, Any]:
    if not project_policy(p)["require_handover"]:
        return True, {"detail": "not required by the project policy"}
    h = _ops(p).get("handover")
    if not h:
        return False, {"detail": "no handover package yet (handover_package)"}
    ok = h.get("version") == p.version and h.get("uat_signed_off") and not h.get("missing")
    return bool(ok), {
        "version": h.get("version"),
        "current_version": p.version,
        "zip": h.get("zip"),
        "uat_signed_off": h.get("uat_signed_off"),
        "missing": h.get("missing"),
    }


def monitoring_configured(s: Session, p: Project) -> tuple[bool, Any]:
    env = project_policy(p)["monitored_env"]
    o = (_ops(p).get("observability") or {}).get(env)
    if not o:
        return False, {"detail": f"no monitoring for {env} (observability_setup, observability_up)"}
    return True, {"env": env, **o}


def backups_configured(s: Session, p: Project) -> tuple[bool, Any]:
    pol = project_policy(p)
    if not pol["require_backups"]:
        return True, {"detail": "not required by the project policy"}
    env = pol["monitored_env"]
    b = (_ops(p).get("backups") or {}).get(env)
    return (
        (True, {"env": env, **b})
        if b
        else (False, {"detail": f"no scheduled backups for {env} (backup_schedule)"})
    )


def dr_drill_recent(s: Session, p: Project) -> tuple[bool, Any]:
    pol = project_policy(p)
    if not pol["require_dr_drill"]:
        return True, {"detail": "not required by the project policy"}
    drills = [d for d in _ops(p).get("dr_drills") or [] if d.get("ok")]
    if not drills:
        return False, {"detail": "no successful disaster-recovery drill (dr_drill)"}
    last = drills[-1]
    age = (datetime.now(UTC) - datetime.fromisoformat(last["at"])).days
    return age <= pol["dr_drill_max_age_days"], {
        **last,
        "age_days": age,
        "max_age_days": pol["dr_drill_max_age_days"],
    }


def no_open_major_incidents(s: Session, p: Project) -> tuple[bool, Any]:
    from sdlc_forge.db.models import Incident

    rows = s.scalars(
        select(Incident).where(
            Incident.project_id == p.id, Incident.severity.in_(["S1", "S2"]), Incident.status != "resolved"
        )
    ).all()
    return not rows, {"open_s1_s2": [f"{i.key} {i.severity} {i.title}" for i in rows]}
