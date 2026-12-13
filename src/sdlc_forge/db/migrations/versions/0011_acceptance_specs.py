"""acceptance specs: executable acceptance scenarios per story

Revision ID: 0011_acceptance_specs
Revises: 0010_ux_design
Create Date: 2026-12-13 15:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011_acceptance_specs"
down_revision: str | None = "0010_ux_design"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "acceptance_specs",
        sa.Column("id", sa.String(26), primary_key=True),
        sa.Column(
            "project_id", sa.String(26), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("story_key", sa.String(16), nullable=False),
        sa.Column("scenarios", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "story_key", name="uq_acceptance_specs_story"),
    )


def downgrade() -> None:
    op.drop_table("acceptance_specs")
