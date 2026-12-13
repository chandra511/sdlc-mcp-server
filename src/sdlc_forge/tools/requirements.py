"""Requirements toolset: stakeholders, requirements, validation, documents, traceability."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from sdlc_forge.services import exports
from sdlc_forge.services import requirements as svc
from sdlc_forge.services.common import (
    NfrCategory,
    Priority,
    Raci,
    RequirementStatus,
    RequirementType,
    StakeholderRole,
    get_project,
)

if TYPE_CHECKING:
    from sdlc_forge.app import App


def register(app: App) -> None:
    ts = app.toolsets

    @ts.tool("requirements", title="Add a stakeholder")
    def stakeholder_add(
        project: str,
        name: str,
        role: StakeholderRole,
        raci: Raci = "I",
        contact: str | None = None,
        notes: str = "",
    ) -> dict[str, Any]:
        """Record a stakeholder with a role and a RACI letter (Responsible, Accountable, Consulted, Informed).
        Exactly who signs off should be 'A'."""
        with app.db.session() as s:
            return svc.add_stakeholder(
                s, get_project(s, project), name=name, role=role, raci=raci, contact=contact, notes=notes
            )

    @ts.tool("requirements", title="List stakeholders", read_only=True, idempotent=True)
    def stakeholder_list(project: str) -> list[dict[str, Any]]:
        """Stakeholders of a project."""
        with app.db.session() as s:
            return svc.list_stakeholders(s, get_project(s, project, allow_archived=True))

    @ts.tool("requirements", title="Remove a stakeholder", destructive=True)
    def stakeholder_remove(project: str, stakeholder_id: str) -> dict[str, Any]:
        """Remove a stakeholder by id (from stakeholder_list)."""
        with app.db.session() as s:
            return svc.remove_stakeholder(s, get_project(s, project), stakeholder_id)

    @ts.tool("requirements", title="Add a requirement")
    def requirement_add(
        project: str,
        title: str,
        type: RequirementType = "functional",
        description: str = "",
        priority: Priority = "should",
        acceptance_criteria: list[str] | None = None,
        nfr_category: NfrCategory | None = None,
        source: str | None = None,
        rationale: str = "",
    ) -> dict[str, Any]:
        """Add a requirement; it gets the next key (REQ-001...) and status 'draft'. Non-functional
        requirements need an nfr_category and a measurable target (e.g. 'p95 latency under 300 ms
        at 200 users').
        Acceptance criteria should be testable statements."""
        with app.db.session() as s:
            return svc.add_requirement(
                s,
                get_project(s, project),
                type_=type,
                title=title,
                description=description,
                priority=priority,
                acceptance_criteria=acceptance_criteria,
                nfr_category=nfr_category,
                source=source,
                rationale=rationale,
            )

    @ts.tool("requirements", title="Update a requirement", idempotent=True)
    def requirement_update(
        project: str,
        key: str,
        title: str | None = None,
        description: str | None = None,
        priority: Priority | None = None,
        status: RequirementStatus | None = None,
        acceptance_criteria: list[str] | None = None,
        nfr_category: NfrCategory | None = None,
        type: RequirementType | None = None,
        source: str | None = None,
        rationale: str | None = None,
    ) -> dict[str, Any]:
        """Change fields of a requirement (only the ones given). Approving a MUST/SHOULD requirement needs
        acceptance criteria. `acceptance_criteria` replaces the whole list."""
        changes = {
            k: v
            for k, v in {
                "title": title,
                "description": description,
                "priority": priority,
                "status": status,
                "acceptance_criteria": acceptance_criteria,
                "nfr_category": nfr_category,
                "type": type,
                "source": source,
                "rationale": rationale,
            }.items()
            if v is not None
        }
        with app.db.session() as s:
            return svc.update_requirement(s, get_project(s, project), key, changes)

    @ts.tool("requirements", title="Approve requirements", idempotent=True)
    def requirements_approve(project: str, keys: list[str]) -> dict[str, Any]:
        """Mark several requirements as approved (after the client or product owner agreed to them)."""
        with app.db.session() as s:
            p = get_project(s, project)
            done = [svc.update_requirement(s, p, k, {"status": "approved"})["key"] for k in keys]
            return {"approved": done}

    @ts.tool("requirements", title="Get a requirement", read_only=True, idempotent=True)
    def requirement_get(project: str, key: str) -> dict[str, Any]:
        """One requirement with the user stories linked to it."""
        with app.db.session() as s:
            return svc.get_requirement(s, get_project(s, project, allow_archived=True), key)

    @ts.tool("requirements", title="List requirements", read_only=True, idempotent=True)
    def requirement_list(
        project: str,
        type: RequirementType | None = None,
        priority: Priority | None = None,
        status: RequirementStatus | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """Requirements, optionally filtered by type, priority, status or a text search."""
        with app.db.session() as s:
            return svc.list_requirements(
                s,
                get_project(s, project, allow_archived=True),
                type_=type,
                priority=priority,
                status=status,
                search=search,
            )

    @ts.tool("requirements", title="Validate requirements", read_only=True, idempotent=True)
    def requirement_validate(project: str) -> dict[str, Any]:
        """Lint the requirements like a business analyst would: missing acceptance criteria, untestable NFRs
        (no measurable number), ambiguous words ('fast', 'user-friendly'), weak modal verbs, likely
        duplicates, and missing NFR categories (performance, security, availability). Errors block the
        requirements -> design gate."""
        with app.db.session() as s:
            return svc.validate(s, get_project(s, project, allow_archived=True))

    @ts.tool("requirements", title="Export requirements documents")
    def requirements_export(
        project: str,
        format: Literal["prd", "srs", "csv"] = "prd",
        dry_run: bool = False,
        include_content: bool = False,
    ) -> dict[str, Any]:
        """Write a Product Requirements Document (docs/prd.md), a Software Requirements Specification
        (docs/srs.md, ISO 29148 layout) or a CSV (docs/requirements.csv) into the project folder.
        With dry_run, nothing is written and a diff is returned."""
        with app.db.session() as s:
            return exports.write_doc(
                s,
                app.workspace,
                get_project(s, project),
                format,
                dry_run=dry_run,
                include_content=include_content,
            )

    @ts.tool("requirements", title="Story traceability")
    def traceability_stories(project: str, write_file: bool = True) -> dict[str, Any]:
        """Story -> endpoints, screens and tests, with gaps: MUST stories without an endpoint, a screen (when
        there is a frontend) or a test that names the story key (skipped stubs do not count). write_file
        writes docs/traceability-stories.md."""
        from sdlc_forge.services import proposal

        with app.db.session() as s:
            p = get_project(s, project)
            return (proposal.document if write_file else lambda s, w, p: proposal.coverage(s, w, p))(
                s, app.workspace, p
            )

    @ts.tool("requirements", title="Traceability matrix", idempotent=True)
    def traceability_matrix(project: str, write_file: bool = False) -> dict[str, Any]:
        """Requirement -> stories -> tasks (-> tests -> releases in later phases), with coverage and gaps:
        requirements with no story and stories with no requirement. With write_file, also writes
        docs/traceability.md."""
        with app.db.session() as s:
            p = get_project(s, project, allow_archived=True)
            out = svc.traceability(s, p)
            if write_file:
                out["file"] = exports.write_doc(
                    s, app.workspace, p, "traceability", dry_run=False, include_content=False
                )
            return out
