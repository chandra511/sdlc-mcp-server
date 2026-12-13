"""delivery flow: stage owners and sign-offs

Revision ID: 0012_delivery_flow
Revises: 0011_acceptance_specs
Create Date: 2026-12-13 17:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012_delivery_flow"
down_revision: str | None = "0011_acceptance_specs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _project() -> sa.Column:  # type: ignore[type-arg]
    return sa.Column(
        "project_id", sa.String(26), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "delivery_flows",
        sa.Column("id", sa.String(26), primary_key=True),
        _project(),
        sa.Column("owners", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", name="uq_delivery_flows_project"),
    )
    op.create_table(
        "stage_signoffs",
        sa.Column("id", sa.String(26), primary_key=True),
        _project(),
        sa.Column("stage", sa.String(32), nullable=False),
        sa.Column("approver", sa.String(200), nullable=False),
        sa.Column("note", sa.Text(), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_stage_signoffs_project_stage", "stage_signoffs", ["project_id", "stage"])


def downgrade() -> None:
    op.drop_index("ix_stage_signoffs_project_stage", table_name="stage_signoffs")
    op.drop_table("stage_signoffs")
    op.drop_table("delivery_flows")
