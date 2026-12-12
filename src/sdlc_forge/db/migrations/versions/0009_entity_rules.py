"""entity rules: workflows, calculated fields and checks on data-model entities

Revision ID: 0009_entity_rules
Revises: 0008_tracker
Create Date: 2026-12-12 13:00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_entity_rules"
down_revision: str | None = "0008_tracker"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("data_entities") as batch:
        batch.add_column(sa.Column("rules", sa.JSON(), nullable=False, server_default="{}"))


def downgrade() -> None:
    with op.batch_alter_table("data_entities") as batch:
        batch.drop_column("rules")
