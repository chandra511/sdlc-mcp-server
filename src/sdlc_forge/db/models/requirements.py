from __future__ import annotations

from sqlalchemy import JSON, Column, ForeignKey, String, Table, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin

story_requirements = Table(
    "story_requirements",
    Base.metadata,
    Column("story_id", ForeignKey("user_stories.id", ondelete="CASCADE"), primary_key=True),
    Column("requirement_id", ForeignKey("requirements.id", ondelete="CASCADE"), primary_key=True),
)


class Requirement(IdMixin, TimestampMixin, Base):
    __tablename__ = "requirements"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_requirements_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    type: Mapped[str] = mapped_column(String(16), nullable=False)  # functional | non_functional | constraint
    nfr_category: Mapped[str | None] = mapped_column(String(32), nullable=True)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    priority: Mapped[str] = mapped_column(String(8), nullable=False, default="should")  # MoSCoW
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="draft")
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    source: Mapped[str | None] = mapped_column(String(200), nullable=True)
    rationale: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # How the design addresses this requirement (mainly NFRs): ["Redis cache for list endpoints", ...]
    design_measures: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
