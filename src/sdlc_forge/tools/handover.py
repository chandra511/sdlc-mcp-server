"""Docs, handover and governance toolsets (Phase 8)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import governance as gov
from sdlc_forge.services import handover as ho
from sdlc_forge.services.common import get_project

if TYPE_CHECKING:
    from sdlc_forge.app import App

DocKind = Literal["readme", "runbook", "user_manual", "onboarding", "contributing", "security_policy", "api"]


def register(app: App) -> None:
    ts = app.toolsets

    def _p(slug: str) -> Any:
        with app.db.session() as s:
            return get_project(s, slug, allow_archived=True)

    # ---- docs ------------------------------------------------------------------------------------------
    @ts.tool("docs", title="Generate documentation")
    def docs_generate(project: str, kinds: list[DocKind] | None = None) -> dict[str, Any]:
        """Write project documentation from the design and recorded evidence: README.md, docs/runbook.md
        (operations, alerts, backups, incidents), docs/user_manual.md (per entity), docs/onboarding.md,
        CONTRIBUTING.md, SECURITY.md and the API reference (docs/api/openapi.json + a Redoc page). All kinds
        by default. Architecture, PRD, SRS and test documents come from their own tools."""
        with app.db.session() as s:
            return ho.docs_generate(s, app.workspace, get_project(s, project), list(kinds or []))

    @ts.tool("docs", title="Build the documentation site", open_world=True)
    async def docs_site_build(project: str) -> dict[str, Any]:
        """Build a searchable static site (MkDocs Material, installed into .sdlc/docs/.venv on first use) from
        docs/ into site/."""
        return await ho.docs_site_build(app.workspace, app.runner, _p(project))

    @ts.tool("docs", title="Publish the API reference")
    def api_docs_publish(project: str) -> dict[str, Any]:
        """Write docs/api/openapi.json (the live spec if openapi_check exported one, else the design) and
        docs/api/index.html, a Redoc page with the spec embedded."""
        with app.db.session() as s:
            return ho.api_docs(s, app.workspace, get_project(s, project))

    # ---- handover ------------------------------------------------------------------------------------------
    @ts.tool("handover", title="Third-party license report")
    async def license_report(project: str) -> dict[str, Any]:
        """Inventory the licenses of the shipped backend and frontend dependencies into docs/licenses.md and
        flag strong copyleft and unknown licenses for review."""
        return await ho.license_report(app.workspace, app.runner, _p(project))

    @ts.tool("handover", title="Write training material")
    def training_material(project: str) -> dict[str, Any]:
        """Write docs/training/ guides for end users, administrators and support, with agendas and hands-on
        exercises."""
        with app.db.session() as s:
            return ho.training_material(s, app.workspace, get_project(s, project))

    @ts.tool("handover", title="Build the handover package")
    def handover_package(project: str, version: str | None = None) -> dict[str, Any]:
        """Assemble handover/<version>/ and a zip for the client: regenerated docs, user manual, training,
        runbook, API reference, architecture and ADRs, release notes, changelog, SBOMs, license report, deploy
        files, an environment checklist (secret names, never values), test and security evidence, known
        issues, contacts, UAT sign-off and SHA256SUMS. Env files, database dumps and keys are never
        included."""
        with app.db.session() as s:
            return ho.handover_package(s, app.workspace, get_project(s, project), version)

    # ---- governance ----------------------------------------------------------------------------------------
    @ts.tool("governance", title="Export the audit log")
    def audit_export(
        project: str,
        format: Literal["jsonl", "csv"] = "jsonl",
        since_days: int | None = None,
        only_tool: str | None = None,
    ) -> dict[str, Any]:
        """Export this server's audit trail for a project (every tool call: when, what, outcome, redacted
        arguments) to .sdlc/exports/ for auditors."""
        with app.db.session() as s:
            return gov.audit_export(
                s, app.workspace, get_project(s, project, allow_archived=True), format, since_days, only_tool
            )

    @ts.tool("governance", title="Show the gate policy", read_only=True, idempotent=True)
    def policy_get(project: str) -> dict[str, Any]:
        """The effective gate policy for a project (coverage minimum, blocking severity, maintenance
        requirements) and what each key means."""
        return gov.policy_get(_p(project))

    @ts.tool("governance", title="Change the gate policy")
    def policy_set(
        project: str,
        key: Literal[
            "coverage_min",
            "block_on_severity",
            "monitored_env",
            "require_backups",
            "require_dr_drill",
            "dr_drill_max_age_days",
            "require_handover",
            "require_dast",
            "require_phase_order",
        ],
        value: str,
        reason: str,
        confirm_token: str | None = None,
    ) -> dict[str, Any]:
        """Override a gate policy value for this project, with a reason that is kept in the history. Relaxing
        a gate (lower coverage, higher blocking severity, dropping a requirement) needs confirmation; only do
        it when the user asks."""
        p = _p(project)
        if gov.weakens(p, key, value):
            gate = app.confirm_gate(
                "policy_set",
                {"project": project, "key": key, "value": value},
                f"Relax the {key} gate for {p.name} to {value}: {reason}",
                confirm_token,
            )
            if gate is not None:
                return gate
        return gov.policy_set(app.workspace, p, key, value, reason)

    @ts.tool("governance", title="Compliance readiness checklist")
    def compliance_checklist(
        project: str,
        framework: Literal["gdpr", "soc2-lite", "iso27001-lite", "asvs-l1", "asvs-l2"] = "soc2-lite",
    ) -> dict[str, Any]:
        """Evaluate engineering controls for GDPR, SOC 2 or ISO 27001 against the recorded evidence (auth,
        password hashing, access control, secrets, scans, SBOM, tests, change management, monitoring,
        backups, restore drills, incidents, personal data and erasure) and write
        docs/compliance/<framework>.md. Controls that need a person are listed as manual."""
        with app.db.session() as s:
            return gov.compliance_checklist(s, app.workspace, get_project(s, project), framework)
