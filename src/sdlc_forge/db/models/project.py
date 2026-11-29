from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, Boolean, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin


class Project(IdMixin, TimestampMixin, Base):
    __tablename__ = "projects"

    slug: Mapped[str] = mapped_column(String(63), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    vision: Mapped[str] = mapped_column(Text, nullable=False, default="")
    methodology: Mapped[str] = mapped_column(String(16), nullable=False, default="scrum")
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="inception")
    stack: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    version: Mapped[str] = mapped_column(String(64), nullable=False, default="0.1.0")
    archived: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    environments: Mapped[list[Environment]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Environment.promotion_order"
    )
    stakeholders: Mapped[list[Stakeholder]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Stakeholder.created_at"
    )


class Environment(IdMixin, TimestampMixin, Base):
    __tablename__ = "environments"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_environments_project_name"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(32), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="compose")
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    protected: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    promotion_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)

    project: Mapped[Project] = relationship(back_populates="environments")


class Stakeholder(IdMixin, TimestampMixin, Base):
    __tablename__ = "stakeholders"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(32), nullable=False)
    raci: Mapped[str] = mapped_column(String(1), nullable=False, default="I")
    contact: Mapped[str | None] = mapped_column(String(320), nullable=True)
    notes: Mapped[str] = mapped_column(Text, nullable=False, default="")

    project: Mapped[Project] = relationship(back_populates="stakeholders")


class KeyCounter(Base):
    """Per-project counters for human keys (REQ-001, STORY-12). Keys are never reused."""

    __tablename__ = "key_counters"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    prefix: Mapped[str] = mapped_column(String(16), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class GateEvaluation(IdMixin, TimestampMixin, Base):
    __tablename__ = "gate_evaluations"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    from_phase: Mapped[str] = mapped_column(String(32), nullable=False)
    to_phase: Mapped[str] = mapped_column(String(32), nullable=False)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    advanced: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    override_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
