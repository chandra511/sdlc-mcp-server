"""External issue-tracker sync: the project's link, per-record sync columns and pulled comments."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin


class TrackedMixin:
    """Columns a synced record (user story, defect) carries.

    ``tracker_ref`` is the external id: a GitHub issue number ("42") or, later, a Jira key ("APP-42").
    ``tracker_hash`` fingerprints what was last pushed (title, body, labels, state) so re-runs skip
    unchanged items; ``tracker_labels`` are the labels last pushed, so stale ones can be removed;
    ``tracker_state`` is the last known remote state ("open" / "closed").
    """

    tracker_ref: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracker_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    tracker_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tracker_labels: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    tracker_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tracker_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TrackerLink(IdMixin, TimestampMixin, Base):
    """One external tracker per project (``provider`` + ``target``, e.g. github + owner/repo)."""

    __tablename__ = "tracker_links"
    __table_args__ = (UniqueConstraint("project_id", name="uq_tracker_links_project_id"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str] = mapped_column(String(200), nullable=False)
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    options: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    last_push_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_pull_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class TrackerComment(IdMixin, TimestampMixin, Base):
    """A comment pulled from the external tracker onto a story or defect (stored once per external id)."""

    __tablename__ = "tracker_comments"
    __table_args__ = (
        UniqueConstraint("project_id", "provider", "external_id", name="uq_tracker_comments_external"),
    )

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(128), nullable=False)
    item_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # story | defect
    item_key: Mapped[str] = mapped_column(String(16), nullable=False)
    author: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    body: Mapped[str] = mapped_column(Text, nullable=False, default="")
    url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
