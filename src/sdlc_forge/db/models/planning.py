from __future__ import annotations

from datetime import date

from sqlalchemy import JSON, Date, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin
from sdlc_forge.db.models.requirements import Requirement, story_requirements
from sdlc_forge.db.models.tracker import TrackedMixin


class Epic(IdMixin, TimestampMixin, Base):
    __tablename__ = "epics"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_epics_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")


class Sprint(IdMixin, TimestampMixin, Base):
    __tablename__ = "sprints"
    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_sprints_project_name"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    goal: Mapped[str] = mapped_column(Text, nullable=False, default="")
    start_date: Mapped[date] = mapped_column(Date, nullable=False)
    end_date: Mapped[date] = mapped_column(Date, nullable=False)
    capacity_points: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="planned")
    velocity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Points committed when the sprint closed (carried-over stories leave the sprint).
    committed_at_close: Mapped[int | None] = mapped_column(Integer, nullable=True)


class UserStory(IdMixin, TimestampMixin, TrackedMixin, Base):
    __tablename__ = "user_stories"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_user_stories_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    epic_id: Mapped[str | None] = mapped_column(ForeignKey("epics.id", ondelete="SET NULL"), nullable=True)
    sprint_id: Mapped[str | None] = mapped_column(
        ForeignKey("sprints.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    as_a: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    i_want: Mapped[str] = mapped_column(Text, nullable=False, default="")
    so_that: Mapped[str] = mapped_column(Text, nullable=False, default="")
    acceptance_criteria: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    story_points: Mapped[int | None] = mapped_column(Integer, nullable=True)
    priority: Mapped[str] = mapped_column(String(8), nullable=False, default="should")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="backlog")

    epic: Mapped[Epic | None] = relationship()
    sprint: Mapped[Sprint | None] = relationship()
    requirements: Mapped[list[Requirement]] = relationship(
        secondary=story_requirements, order_by=Requirement.key
    )
    tasks: Mapped[list[Task]] = relationship(back_populates="story", order_by="Task.created_at")


class Task(IdMixin, TimestampMixin, Base):
    __tablename__ = "tasks"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_tasks_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    story_id: Mapped[str | None] = mapped_column(
        ForeignKey("user_stories.id", ondelete="SET NULL"), nullable=True
    )
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    type: Mapped[str] = mapped_column(String(16), nullable=False, default="feature")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="todo")
    assignee: Mapped[str | None] = mapped_column(String(200), nullable=True)
    estimate_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    branch: Mapped[str | None] = mapped_column(String(200), nullable=True)

    story: Mapped[UserStory | None] = relationship(back_populates="tasks")


class Risk(IdMixin, TimestampMixin, Base):
    __tablename__ = "risks"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_risks_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    probability: Mapped[int] = mapped_column(Integer, nullable=False)  # 1-5
    impact: Mapped[int] = mapped_column(Integer, nullable=False)  # 1-5
    mitigation: Mapped[str] = mapped_column(Text, nullable=False, default="")
    owner: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    tags: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
