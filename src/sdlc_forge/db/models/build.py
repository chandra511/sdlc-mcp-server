"""Build artifacts: container images built (and pushed) for a project version."""

from __future__ import annotations

from typing import Any

from sqlalchemy import JSON, BigInteger, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin


class Build(IdMixin, TimestampMixin, Base):
    __tablename__ = "builds"
    __table_args__ = (Index("ix_builds_project_component", "project_id", "component"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    component: Mapped[str] = mapped_column(String(32), nullable=False)  # backend | frontend
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    image: Mapped[str] = mapped_column(String(300), nullable=False)  # repository:tag
    image_id: Mapped[str | None] = mapped_column(
        String(80), nullable=True
    )  # sha256 of the local image config
    repo_digest: Mapped[str | None] = mapped_column(String(400), nullable=True)  # registry digest after push
    commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="built"
    )  # built | pushed | failed
    size_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    labels: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
