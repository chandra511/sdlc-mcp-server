"""Environments' secrets, deployments and releases."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin


class Secret(IdMixin, TimestampMixin, Base):
    """An environment secret, encrypted at rest (Fernet). The value is never returned by any tool."""

    __tablename__ = "secrets"
    __table_args__ = (UniqueConstraint("environment_id", "name", name="uq_secrets_environment_name"),)

    environment_id: Mapped[str] = mapped_column(
        ForeignKey("environments.id", ondelete="CASCADE"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(16), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="set")  # set | generated
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Deployment(IdMixin, TimestampMixin, Base):
    __tablename__ = "deployments"
    __table_args__ = (Index("ix_deployments_environment", "environment_id"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    environment_id: Mapped[str] = mapped_column(
        ForeignKey("environments.id", ondelete="CASCADE"), nullable=False
    )
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    # component -> {"image": ..., "image_id": ...}
    images: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    strategy: Mapped[str] = mapped_column(String(16), nullable=False, default="recreate")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    # running | healthy | failed | rolled_back | superseded
    health: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    steps: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    backup: Mapped[str | None] = mapped_column(String(300), nullable=True)
    rollback_of: Mapped[str | None] = mapped_column(String(26), nullable=True)
    promoted_from: Mapped[str | None] = mapped_column(String(26), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Release(IdMixin, TimestampMixin, Base):
    __tablename__ = "releases"
    __table_args__ = (UniqueConstraint("project_id", "version", name="uq_releases_project_version"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    # draft | candidate | approved | released | yanked
    candidate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changelog: Mapped[str] = mapped_column(Text, nullable=False, default="")
    notes_path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    git_tag: Mapped[str | None] = mapped_column(String(100), nullable=True)
    approved_by: Mapped[str | None] = mapped_column(String(200), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    approval_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    artifacts: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    gate_results: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    yank_reason: Mapped[str | None] = mapped_column(Text, nullable=True)


class Incident(IdMixin, TimestampMixin, Base):
    __tablename__ = "incidents"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_incidents_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    severity: Mapped[str] = mapped_column(String(4), nullable=False)  # S1..S4
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")  # open|mitigated|resolved
    environment: Mapped[str | None] = mapped_column(String(32), nullable=True)
    commander: Mapped[str | None] = mapped_column(String(200), nullable=True)
    timeline: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    impact: Mapped[str] = mapped_column(Text, nullable=False, default="")
    root_cause: Mapped[str | None] = mapped_column(Text, nullable=True)
    actions: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    postmortem_path: Mapped[str | None] = mapped_column(String(300), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
