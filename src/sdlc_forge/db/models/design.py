"""Design-phase records: ADRs, components (C4), API endpoints, data entities, threats."""

from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import JSON, Boolean, Date, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin


class ArchitectureDecision(IdMixin, TimestampMixin, Base):
    __tablename__ = "adrs"
    __table_args__ = (UniqueConstraint("project_id", "number", name="uq_adrs_project_number"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="proposed")
    context: Mapped[str] = mapped_column(Text, nullable=False, default="")
    decision: Mapped[str] = mapped_column(Text, nullable=False, default="")
    consequences: Mapped[str] = mapped_column(Text, nullable=False, default="")
    alternatives: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    deciders: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    decided_on: Mapped[date | None] = mapped_column(Date, nullable=True)
    supersedes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    superseded_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    requirement_keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)


class Component(IdMixin, TimestampMixin, Base):
    __tablename__ = "components"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_components_project_name"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    technology: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    responsibilities: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # [{"to": "<component>", "label": "...", "protocol": "HTTPS/JSON"}]
    relations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)


class ApiEndpoint(IdMixin, TimestampMixin, Base):
    __tablename__ = "api_endpoints"
    __table_args__ = (UniqueConstraint("project_id", "method", "path", name="uq_api_endpoints_route"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    method: Mapped[str] = mapped_column(String(8), nullable=False)
    path: Mapped[str] = mapped_column(String(300), nullable=False)
    operation_id: Mapped[str] = mapped_column(String(120), nullable=False)
    summary: Mapped[str] = mapped_column(String(300), nullable=False, default="")
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    component: Mapped[str | None] = mapped_column(String(100), nullable=True)
    auth_required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    roles: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    # "Entity.create" | "Entity.update" | inline JSON schema | None
    request_body: Mapped[Any] = mapped_column(JSON, nullable=True)
    # "Entity.read" | "Entity.list" | inline JSON schema | None
    response: Mapped[Any] = mapped_column(JSON, nullable=True)
    query_params: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    status_codes: Mapped[list[int]] = mapped_column(JSON, nullable=False, default=list)
    requirement_keys: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)


class DataEntity(IdMixin, TimestampMixin, Base):
    __tablename__ = "data_entities"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_data_entities_project_name"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    table_name: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    id_type: Mapped[str] = mapped_column(String(16), nullable=False, default="integer")
    fields: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    relations: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    indexes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    timestamps: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    soft_delete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # business rules: {"workflow": {...} | None, "computed": [...], "checks": [...]} (see services/rules.py)
    rules: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class Threat(IdMixin, TimestampMixin, Base):
    __tablename__ = "threats"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_threats_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)  # STRIDE
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    target: Mapped[str | None] = mapped_column(String(300), nullable=True)
    likelihood: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    impact: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    mitigation: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="manual")  # generated | manual
    signature: Mapped[str | None] = mapped_column(String(200), nullable=True)


class UxDesign(IdMixin, TimestampMixin, Base):
    """The UX design of a project: personas, screens, journeys and the design system (services/ux.py)."""

    __tablename__ = "ux_designs"
    __table_args__ = (UniqueConstraint("project_id", name="uq_ux_designs_project"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    personas: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    screens: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    journeys: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    theme: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class AcceptanceSpec(IdMixin, TimestampMixin, Base):
    """Executable acceptance scenarios of one story (services/acceptance.py), one or more per criterion."""

    __tablename__ = "acceptance_specs"
    __table_args__ = (UniqueConstraint("project_id", "story_key", name="uq_acceptance_specs_story"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    story_key: Mapped[str] = mapped_column(String(16), nullable=False)
    scenarios: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)


class DeliveryFlow(IdMixin, TimestampMixin, Base):
    """The team-by-team delivery flow of a project (services/flow.py): who owns each stage."""

    __tablename__ = "delivery_flows"
    __table_args__ = (UniqueConstraint("project_id", name="uq_delivery_flows_project"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    owners: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)


class StageSignoff(IdMixin, TimestampMixin, Base):
    """A person's sign-off of a delivery stage, with the checks as they were at that moment."""

    __tablename__ = "stage_signoffs"
    __table_args__ = (Index("ix_stage_signoffs_project_stage", "project_id", "stage"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    stage: Mapped[str] = mapped_column(String(32), nullable=False)
    approver: Mapped[str] = mapped_column(String(200), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False, default="")
    evidence: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
