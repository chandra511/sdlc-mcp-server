"""Quality evidence: test runs, scan runs, normalised findings (quality and security) and defects."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from sdlc_forge.db.base import Base, IdMixin, TimestampMixin
from sdlc_forge.db.models.tracker import TrackedMixin


class TestRun(IdMixin, TimestampMixin, Base):
    __test__ = False  # not a pytest test class
    __tablename__ = "test_runs"
    __table_args__ = (Index("ix_test_runs_project_kind", "project_id", "kind"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    kind: Mapped[str] = mapped_column(String(24), nullable=False)  # backend | frontend | e2e | smoke | perf
    tool: Mapped[str] = mapped_column(String(32), nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    passed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    errors: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    coverage: Mapped[float | None] = mapped_column(Float, nullable=True)
    duration_seconds: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    failures: Mapped[list[dict[str, Any]]] = mapped_column(JSON, nullable=False, default=list)
    details: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)


class ScanRun(IdMixin, TimestampMixin, Base):
    __tablename__ = "scan_runs"
    __table_args__ = (Index("ix_scan_runs_project_category", "project_id", "category"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    category: Mapped[str] = mapped_column(
        String(24), nullable=False
    )  # lint | typecheck | sast | dependencies ...
    tool: Mapped[str] = mapped_column(String(32), nullable=False)
    target: Mapped[str] = mapped_column(String(32), nullable=False, default="")  # backend | frontend | repo
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False)
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    commit_sha: Mapped[str | None] = mapped_column(String(40), nullable=True)


class Finding(IdMixin, TimestampMixin, Base):
    __tablename__ = "findings"
    __table_args__ = (
        UniqueConstraint("project_id", "fingerprint", name="uq_findings_project_fingerprint"),
        Index("ix_findings_project_status", "project_id", "status"),
    )

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    category: Mapped[str] = mapped_column(String(16), nullable=False)  # quality | security
    scan_category: Mapped[str] = mapped_column(String(24), nullable=False)
    tool: Mapped[str] = mapped_column(String(32), nullable=False)
    rule: Mapped[str] = mapped_column(String(120), nullable=False)
    severity: Mapped[str] = mapped_column(String(10), nullable=False)  # critical | high | medium | low | info
    title: Mapped[str] = mapped_column(Text, nullable=False)
    file: Mapped[str | None] = mapped_column(String(500), nullable=True)
    line: Mapped[int | None] = mapped_column(Integer, nullable=True)
    package: Mapped[str | None] = mapped_column(String(200), nullable=True)
    version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fixed_version: Mapped[str | None] = mapped_column(String(200), nullable=True)
    advisory: Mapped[str | None] = mapped_column(String(120), nullable=True)  # CVE / GHSA / PYSEC id
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    triage_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Defect(IdMixin, TimestampMixin, TrackedMixin, Base):
    __tablename__ = "defects"
    __table_args__ = (UniqueConstraint("project_id", "key", name="uq_defects_project_key"),)

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    key: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(300), nullable=False)
    severity: Mapped[str] = mapped_column(String(4), nullable=False)  # S1..S4
    priority: Mapped[str] = mapped_column(String(4), nullable=False, default="P3")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    steps: Mapped[str] = mapped_column(Text, nullable=False, default="")
    expected: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actual: Mapped[str] = mapped_column(Text, nullable=False, default="")
    environment: Mapped[str | None] = mapped_column(String(32), nullable=True)
    found_in_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    fixed_in_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    story_key: Mapped[str | None] = mapped_column(String(16), nullable=True)
    test_name: Mapped[str | None] = mapped_column(String(500), nullable=True)
    assignee: Mapped[str | None] = mapped_column(String(200), nullable=True)
