"""ux design: personas, screens, journeys and the design system of a project

Revision ID: 0010_ux_design
Revises: 0009_entity_rules
Create Date: 2026-12-12 19:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_ux_design"
down_revision: str | None = "0009_entity_rules"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "ux_designs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column(
            "project_id", sa.String(26), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("personas", sa.JSON(), nullable=False),
        sa.Column("screens", sa.JSON(), nullable=False),
        sa.Column("journeys", sa.JSON(), nullable=False),
        sa.Column("theme", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", name="uq_ux_designs_project"),
    )


def downgrade() -> None:
    op.drop_table("ux_designs")
