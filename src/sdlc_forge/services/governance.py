"""Governance: audit-log export, per-project gate policy, and compliance checklists (GDPR, SOC 2 and ISO 27001
"lite") evaluated from the evidence SDLC Forge has recorded."""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sdlc_forge.core.errors import SDLCError
from sdlc_forge.core.templates import render
from sdlc_forge.core.workspace import Workspace
from sdlc_forge.db.models import ApiEndpoint, AuditEvent, DataEntity, Project, Release, Threat
from sdlc_forge.services import findings as fnd
from sdlc_forge.services import gate_evidence as ev
from sdlc_forge.services import ops, packs
from sdlc_forge.services.projects import ensure_ignored

SEVERITY_ORDER = ("low", "medium", "high", "critical")
FRAMEWORKS = ("gdpr", "soc2-lite", "iso27001-lite", "asvs-l1", "asvs-l2")
PERSONAL = re.compile(
    r"(^|_)(email|e_mail|first_name|last_name|full_name|name|phone|mobile|address|street|city|postcode|zip|"
    r"birth|dob|ssn|passport|national_id|ip_address|location|gender)($|_)"
)


def _now() -> datetime:
    return datetime.now(UTC)


# ---- audit export ----------------------------------------------------------------------------------------


def audit_export(
    s: Session, workspace: Workspace, project: Project, fmt: str, since_days: int | None, tool: str | None
) -> dict[str, Any]:
    if fmt not in ("jsonl", "csv"):
        raise SDLCError("format is jsonl or csv")
    stmt = select(AuditEvent).where(AuditEvent.project == project.slug)
    if since_days:
        stmt = stmt.where(AuditEvent.occurred_at >= _now() - timedelta(days=since_days))
    if tool:
        stmt = stmt.where(AuditEvent.tool == tool)
    rows: list[dict[str, Any]] = [
        {
            "occurred_at": e.occurred_at.isoformat(),
            "tool": e.tool,
            "project": e.project,
            "actor": e.actor,
            "outcome": e.outcome,
            "error": e.error,
            "duration_ms": round(e.duration_ms, 1),
            "result_sha256": e.result_sha256,
            "args": e.args_redacted,  # redacted when recorded: secrets never reach the audit log
        }
        for e in s.scalars(stmt.order_by(AuditEvent.occurred_at))
    ]
    stamp = _now().strftime("%Y%m%d-%H%M%S")
    ensure_ignored(workspace.project_dir(project.slug))
    path = workspace.project_path(project.slug, f".sdlc/exports/audit-{stamp}.{fmt}")
    if fmt == "jsonl":
        text = "".join(json.dumps(r, default=str) + "\n" for r in rows)
    else:
        buf = io.StringIO()
        w = csv.DictWriter(buf, fieldnames=list(rows[0]) if rows else ["occurred_at"], lineterminator="\n")
        w.writeheader()
        for r in rows:
            w.writerow({**r, "args": json.dumps(r["args"], default=str)})
        text = buf.getvalue()
    workspace.write_text(path, text)
    outcomes: dict[str, int] = {}
    for r in rows:
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
    return {"file": workspace.relative(path), "events": len(rows), "outcomes": outcomes}


# ---- policy ----------------------------------------------------------------------------------------------


def policy_get(project: Project) -> dict[str, Any]:
    return {
        "effective": ev.project_policy(project),
        "server_defaults": {k: ev.POLICY[k] for k in ("coverage_min", "block_on_severity")},
        "keys": {
            "coverage_min": "minimum backend line coverage % for implementation -> testing",
            "block_on_severity": "lowest open dependency-finding severity that blocks testing -> staging",
            "monitored_env": "environment that must have monitoring and backups to enter maintenance",
            "require_backups": "scheduled backups required to enter maintenance",
            "require_dr_drill": "a successful disaster-recovery drill required to enter maintenance",
            "dr_drill_max_age_days": "how recent that drill must be",
            "require_handover": "a complete handover package required to enter maintenance",
            "require_dast": "a DAST scan with no open high-risk issues required to enter release",
            "require_phase_order": "tools that change the project run only once it reaches their phase",
        },
    }


def _coerce(key: str, value: Any) -> Any:
    if key == "coverage_min":
        v = int(value)
        if not 0 <= v <= 100:
            raise SDLCError("coverage_min is 0-100")
        return v
    if key == "block_on_severity":
        if value not in SEVERITY_ORDER:
            raise SDLCError(f"block_on_severity is one of {SEVERITY_ORDER}")
        return value
    if key == "dr_drill_max_age_days":
        v = int(value)
        if not 1 <= v <= 365:
            raise SDLCError("dr_drill_max_age_days is 1-365")
        return v
    if key.startswith("require_"):
        if isinstance(value, bool):
            return value
        if str(value).lower() in ("true", "false"):
            return str(value).lower() == "true"
        raise SDLCError(f"{key} is true or false")
    if key == "monitored_env":
        return str(value)
    raise SDLCError(f"unknown policy key {key!r}; keys: {sorted(ev.PROJECT_POLICY_DEFAULTS)}")


def weakens(project: Project, key: str, value: Any) -> bool:
    """True when the change relaxes a gate (needs explicit confirmation)."""
    cur = ev.project_policy(project)[key]
    new = _coerce(key, value)
    if key == "coverage_min":
        return bool(new < cur)
    if key == "dr_drill_max_age_days":
        return bool(new > cur)
    if key == "block_on_severity":
        return SEVERITY_ORDER.index(new) > SEVERITY_ORDER.index(cur)
    if key.startswith("require_"):
        return bool(cur) and not new
    return key == "monitored_env" and new != cur


def policy_set(workspace: Workspace, project: Project, key: str, value: Any, reason: str) -> dict[str, Any]:
    new = _coerce(key, value)
    path = workspace.project_path(project.slug, ".sdlc/policy.json")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    before = ev.project_policy(project)[key]
    data[key] = new
    history = data.get("_history", [])
    history.append(
        {"at": _now().isoformat(timespec="seconds"), "key": key, "from": before, "to": new, "reason": reason}
    )
    data["_history"] = history[-50:]
    workspace.write_text(path, json.dumps(data, indent=2, sort_keys=True) + "\n")
    return {"key": key, "from": before, "to": new, "effective": ev.project_policy(project)}


# ---- compliance checklists ----------------------------------------------------------------------------------

Check = Callable[[Session, Workspace, Project], tuple[str, str]]


def _file_contains(workspace: Workspace, project: Project, rel: str, needle: str) -> bool:
    path = workspace.project_dir(project.slug) / rel
    return path.is_file() and needle in path.read_text(encoding="utf-8", errors="replace")


def _marker(p: Project, control: str) -> tuple[str, str]:
    """The file and marker the project's backend pack uses for a control (see packs.base.BackendPack)."""
    m = packs.backend_pack(p).governance[control]
    return m.path, m.needle


def c_authentication(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    rel, needle = _marker(p, "authentication")
    return (
        ("pass", f"JWT sign-in with refresh tokens and lockout ({rel})")
        if _file_contains(w, p, rel, needle)
        else ("fail", "no authentication module; run backend_add_auth")
    )


def c_password_hashing(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok = _file_contains(w, p, *_marker(p, "passwords"))
    return ("pass", "Argon2id password hashing") if ok else ("fail", "no Argon2 password hashing found")


def c_rbac(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    eps = s.scalars(select(ApiEndpoint).where(ApiEndpoint.project_id == p.id)).all()
    open_writes = [
        f"{e.method} {e.path}"
        for e in eps
        if e.method != "GET"
        and not e.auth_required
        and not e.path.endswith(("/login", "/refresh", "/register", "/token"))
    ]
    roles = sorted({r for e in eps for r in e.roles})
    if open_writes:
        return "fail", f"write endpoints without authentication: {', '.join(open_writes[:5])}"
    return "pass", f"every write endpoint requires authentication; roles in use: {', '.join(roles) or 'none'}"


def c_security_headers(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok = _file_contains(w, p, *_marker(p, "headers"))
    return (
        ("pass", "nosniff, frame denial, no-referrer and HSTS headers")
        if ok
        else ("fail", "security headers middleware not found")
    )


def c_secrets(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    gi = w.project_dir(p.slug) / ".gitignore"
    ignored = gi.is_file() and ".env" in gi.read_text(encoding="utf-8")
    clean = fnd.latest_scan(s, p, "secrets")
    if not ignored:
        return "fail", ".env files are not git-ignored"
    if clean is None:
        return "fail", "the secret scan has never run (secret_scan)"
    blocking = fnd.open_findings(s, p, "secrets", "medium")
    return (
        ("pass", "secrets encrypted in the vault, env files git-ignored, secret scan clean")
        if not blocking
        else ("fail", f"{len(blocking)} open secret finding(s)")
    )


def c_vulnerability_mgmt(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok, evd = ev.dependencies_clean(s, p)
    sast_ok, _ = ev.sast_clean(s, p)
    if ok and sast_ok:
        return "pass", "dependency audit and SAST clean at the blocking threshold"
    return "fail", f"dependency audit or SAST not clean: {json.dumps(evd, default=str)[:200]}"


def c_sbom(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    files = (
        sorted((w.project_dir(p.slug) / "sbom").glob("*.cdx.json"))
        if (w.project_dir(p.slug) / "sbom").is_dir()
        else []
    )
    return (
        ("pass", f"CycloneDX SBOMs: {', '.join(f.name for f in files)}")
        if files
        else ("fail", "no SBOM (sbom_generate)")
    )


def c_licenses(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok = (w.project_dir(p.slug) / "docs/licenses.md").is_file()
    return (
        ("pass", "third-party license inventory (docs/licenses.md)")
        if ok
        else ("fail", "no license report (license_report)")
    )


def c_threat_model(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    threats = s.scalars(select(Threat).where(Threat.project_id == p.id)).all()
    open_high = [t.key for t in threats if t.status == "open" and t.likelihood * t.impact >= 15]
    if not threats:
        return "fail", "no threat model (threat_model_generate)"
    if open_high:
        return "fail", f"high-risk threats still open: {', '.join(open_high[:5])}"
    return "pass", f"{len(threats)} threats analysed (STRIDE); none high-risk open"


def c_testing(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok, evd = ev.unit_tests_green(s, p)
    cov_ok, cov = ev.coverage(s, p)
    return (
        ("pass", f"tests green, coverage {cov.get('coverage')}%")
        if ok and cov_ok
        else ("fail", f"tests or coverage not at policy: {json.dumps({**evd, **cov}, default=str)[:200]}")
    )


def c_change_mgmt(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    root = w.project_dir(p.slug)
    ci = (root / ".github/workflows").is_dir() or (root / ".gitlab-ci.yml").is_file()
    rel = s.scalars(select(Release).where(Release.project_id == p.id, Release.status == "released")).all()
    unapproved = [r.version for r in rel if not r.approved_by]
    if not ci:
        return "fail", "no CI pipeline (cicd_generate)"
    if unapproved:
        return "fail", f"released without recorded approval: {', '.join(unapproved)}"
    return "pass", f"CI on every change; {len(rel)} release(s), all approved before production"


def c_monitoring(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    ok, evd = ev.monitoring_configured(s, p)
    return ("pass" if ok else "fail"), (
        f"Prometheus alerts and Grafana for {evd.get('env')}" if ok else evd["detail"]
    )


def c_backups(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    b = ops.load(w, p)["backups"]
    return (
        ("pass", "scheduled: " + ", ".join(f"{k} every {v['interval_hours']} h" for k, v in b.items()))
        if b
        else ("fail", "no scheduled backups (backup_schedule)")
    )


def c_dr(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    drills = [d for d in ops.load(w, p)["dr_drills"] if d.get("ok")]
    if not drills:
        return "fail", "no successful restore test (dr_drill)"
    d = drills[-1]
    return "pass", f"last restore test {d['at']} (RTO {d['rto_seconds']} s, RPO {d['rpo_hours']} h)"


def c_incident(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    runbook = (w.project_dir(p.slug) / "docs/runbook.md").is_file()
    ok, evd = ev.no_open_major_incidents(s, p)
    if not runbook:
        return "fail", "no runbook with the incident process (docs_generate runbook)"
    return (
        ("pass", "documented incident process; postmortems in docs/postmortems")
        if ok
        else ("fail", f"open major incidents: {evd['open_s1_s2']}")
    )


def _personal_fields(s: Session, p: Project) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for e in s.scalars(select(DataEntity).where(DataEntity.project_id == p.id)):
        names = [f["name"] for f in e.fields if PERSONAL.search(str(f.get("name", "")).lower())]
        if names:
            out[e.name] = names
    return out


def c_data_inventory(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    pf = _personal_fields(s, p)
    if not pf:
        return "manual", "no personal-data fields detected by name; confirm with the data owner"
    return "manual", "personal data found in " + "; ".join(
        f"{k}: {', '.join(v)}" for k, v in pf.items()
    ) + ". Record purpose, lawful basis and retention for each."


def c_erasure(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
    pf = _personal_fields(s, p)
    eps = s.scalars(
        select(ApiEndpoint).where(ApiEndpoint.project_id == p.id, ApiEndpoint.method == "DELETE")
    ).all()
    deletable = {e.path for e in eps}
    missing = [
        ent
        for ent in pf
        if not any(ent.lower() in path.lower() or ent.lower() + "s" in path.lower() for path in deletable)
    ]
    if not pf:
        return "manual", "no personal data detected"
    return (
        ("pass", f"DELETE endpoints exist for {', '.join(pf)}")
        if not missing
        else ("fail", f"no DELETE endpoint for entities with personal data: {', '.join(missing)}")
    )


def _scan_clean(category: str, threshold: str, label: str, tool_hint: str) -> Check:
    def check(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
        run = fnd.latest_scan(s, p, category)
        if run is None:
            return "fail", f"{label} has never run ({tool_hint})"
        blocking = fnd.open_findings(s, p, category, threshold)
        if blocking:
            return "fail", f"{len(blocking)} open {label} finding(s) at {threshold} or above"
        return "pass", f"{label} clean at {threshold} (last run {run.created_at:%Y-%m-%d})"

    return check


def _code_has(control: str, ok_text: str, fail_text: str) -> Check:
    def check(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
        return ("pass", ok_text) if _file_contains(w, p, *_marker(p, control)) else ("fail", fail_text)

    return check


c_dast = _scan_clean("dast", "high", "the DAST scan", "dast_scan")
c_dast_medium = _scan_clean("dast", "medium", "the DAST scan", "dast_scan")
c_headers_scan = _scan_clean("headers", "medium", "the security headers check", "security_headers_check")
c_container = _scan_clean("container", "high", "the container image scan", "container_scan")
c_dockerfile = _scan_clean("dockerfile", "high", "the Dockerfile check", "dockerfile_check")
c_lockout = _code_has(
    "lockout",
    "repeated failed logins lock the account",
    "no login throttling or lockout found",
)
c_session = _code_has(
    "refresh",
    "short-lived access tokens with refresh tokens",
    "no token refresh flow found",
)
c_validation = _code_has(
    "validation",
    "requests are validated by schemas generated from the design",
    "no generated API with schema validation",
)
c_errors = _code_has(
    "errors",
    "central error handlers return problem details without stack traces",
    "no central error handling found",
)
c_logging = _code_has(
    "logging",
    "structured JSON logs with request ids",
    "no structured request logging found",
)


def _manual(text: str) -> Check:
    def check(s: Session, w: Workspace, p: Project) -> tuple[str, str]:
        return "manual", text

    return check


CONTROLS: dict[str, list[tuple[str, str, Check]]] = {
    "asvs-l1": [
        ("V1.1", "Secure development lifecycle: threat model", c_threat_model),
        ("V2.1", "Password security: stored with an approved slow hash", c_password_hashing),
        ("V2.2", "General authenticator security: brute-force protection", c_lockout),
        ("V3.2", "Session binding: short-lived tokens, refresh", c_session),
        ("V4.1", "Access control enforced on the server for every write", c_rbac),
        ("V5.1", "Input validation on every request", c_validation),
        ("V7.1", "Log content: structured, with request ids, no secrets", c_logging),
        ("V7.4", "Error handling: no stack traces or internals to users", c_errors),
        ("V8.3", "Sensitive private data identified", c_data_inventory),
        (
            "V9.1",
            "TLS for all client connectivity",
            _manual("terminate TLS at the ingress; HSTS is sent outside dev"),
        ),
        ("V10.3", "Application integrity: dependencies free of known vulnerabilities", c_vulnerability_mgmt),
        ("V14.2", "Dependency inventory (SBOM)", c_sbom),
        ("V14.4", "HTTP security headers", c_headers_scan),
        ("V14.1", "Build and deploy: hardened container definitions", c_dockerfile),
        ("V2.5", "Credential recovery is secure", _manual("review the password reset flow if one is added")),
        (
            "V11.1",
            "Business logic: limits and anti-automation",
            _manual("decide rate limits per business flow"),
        ),
        ("V12.1", "File upload limits and types", _manual("not generated; review any upload endpoint")),
        ("V13.1", "Web service security: dynamic scan", c_dast),
    ],
    "gdpr": [
        ("Art. 5 / 30", "Records of processing: what personal data, why, how long", c_data_inventory),
        ("Art. 17", "Right to erasure: personal data can be deleted", c_erasure),
        ("Art. 25", "Data protection by design: threats analysed and mitigated", c_threat_model),
        ("Art. 25", "Access limited to authenticated users", c_authentication),
        ("Art. 32(1a)", "Passwords and secrets protected", c_password_hashing),
        (
            "Art. 32(1a)",
            "Encryption in transit (TLS at the ingress / load balancer)",
            _manual("terminate TLS in front of the app; HSTS is already sent outside development"),
        ),
        (
            "Art. 32(1b)",
            "Ongoing confidentiality and integrity: vulnerabilities managed",
            c_vulnerability_mgmt,
        ),
        ("Art. 32(1c)", "Restore availability after an incident: backups", c_backups),
        ("Art. 32(1d)", "Regular testing of the measures: restore drill", c_dr),
        ("Art. 33/34", "Breach detection and notification within 72 hours", c_incident),
        (
            "Art. 28",
            "Processor agreements (hosting, e-mail, analytics)",
            _manual("sign DPAs with each processor"),
        ),
        ("Art. 13/14", "Privacy notice shown to users", _manual("publish a privacy notice in the app")),
        ("Art. 35", "Data protection impact assessment when risk is high", _manual("decide with the DPO")),
    ],
    "soc2-lite": [
        ("CC3.2", "Risk assessment (threat model)", c_threat_model),
        ("CC6.1", "Logical access: authentication", c_authentication),
        ("CC6.1", "Logical access: authorisation on every write", c_rbac),
        ("CC6.1", "Credentials stored securely", c_password_hashing),
        ("CC6.1", "Secrets management", c_secrets),
        ("CC6.6", "Boundary protection: security headers", c_security_headers),
        ("CC6.7", "Data in transit encrypted", _manual("TLS at the ingress; verify the certificate setup")),
        ("CC7.1", "Vulnerability management", c_vulnerability_mgmt),
        ("CC7.2", "System monitoring and alerting", c_monitoring),
        ("CC7.3-7.5", "Incident response", c_incident),
        ("CC8.1", "Change management", c_change_mgmt),
        ("CC8.1", "Testing before release", c_testing),
        ("A1.2", "Backups", c_backups),
        ("A1.3", "Recovery testing", c_dr),
        ("CC2.2", "Access reviews of production and tools", _manual("review who has access every quarter")),
    ],
    "iso27001-lite": [
        ("A.5.12", "Classification of information", c_data_inventory),
        ("A.5.15", "Access control", c_rbac),
        ("A.5.24-5.27", "Incident management", c_incident),
        ("A.5.32", "Intellectual property: third-party licenses", c_licenses),
        ("A.8.5", "Secure authentication", c_authentication),
        ("A.8.5", "Password storage", c_password_hashing),
        ("A.8.8", "Technical vulnerabilities", c_vulnerability_mgmt),
        ("A.8.9", "Configuration management: SBOM and pinned images", c_sbom),
        ("A.8.13", "Information backup", c_backups),
        ("A.8.14", "Redundancy and recovery tested", c_dr),
        ("A.8.16", "Monitoring activities", c_monitoring),
        ("A.8.24", "Use of cryptography: secrets", c_secrets),
        ("A.8.25-8.29", "Secure development lifecycle and testing", c_testing),
        ("A.8.32", "Change management", c_change_mgmt),
        ("A.6.3", "Security awareness training", _manual("record training of the team")),
    ],
}

CONTROLS["asvs-l2"] = [
    *CONTROLS["asvs-l1"],
    ("V1.14", "Configuration architecture: container images scanned", c_container),
    ("V6.4", "Secret management: secrets in a vault, never in code", c_secrets),
    ("V7.2", "Log processing: monitored with alerting", c_monitoring),
    ("V13.2", "RESTful web services: no medium-risk DAST findings", c_dast_medium),
    ("V8.1", "Data protection: backups restore", c_dr),
    (
        "V1.5",
        "Input and output architecture reviewed",
        _manual("review the trust boundaries in the threat model"),
    ),
]


def compliance_checklist(
    s: Session, workspace: Workspace, project: Project, framework: str
) -> dict[str, Any]:
    if framework not in CONTROLS:
        raise SDLCError(f"framework is one of {list(FRAMEWORKS)}")
    rows = []
    for ref, title, check in CONTROLS[framework]:
        try:
            status, evidence = check(s, workspace, project)
        except Exception as exc:  # a broken check must not hide the others
            status, evidence = "fail", f"could not evaluate: {exc}"[:300]
        rows.append({"ref": ref, "control": title, "status": status, "evidence": evidence})
    counts = {k: sum(1 for r in rows if r["status"] == k) for k in ("pass", "fail", "manual")}
    path = workspace.project_path(project.slug, f"docs/compliance/{framework}.md")
    workspace.write_text(
        path,
        render(
            "docs/compliance.md.j2",
            project=project,
            framework=framework,
            rows=rows,
            counts=counts,
            generated_at=_now().isoformat(timespec="seconds"),
        ),
    )
    return {
        "framework": framework,
        "file": workspace.relative(path),
        **counts,
        "failing": [f"{r['ref']} {r['control']}: {r['evidence']}" for r in rows if r["status"] == "fail"],
        "note": "automated evidence only; this is a readiness checklist, not a certification or legal advice",
    }
