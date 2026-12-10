"""R13: deep enrich — supplier_card_history gains source/initiator (who wrote
the row, through which surface) and a global app_counters table for
agent-driven stats that are not tied to a discovery run.

Revision ID: c8f1b4d6e9a0
Revises: c5d8e9f2a3b4
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import BIGINT

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c8f1b4d6e9a0"
down_revision: str | sa.Sequence[str] | None = "c5d8e9f2a3b4"
branch_labels: str | sa.Sequence[str] | None = None
depends_on: str | sa.Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "supplier_card_history",
        sa.Column("source", sa.String(24), server_default="card_edit", nullable=False),
    )
    op.add_column(
        "supplier_card_history",
        sa.Column("initiator", sa.String(16), server_default="manager", nullable=False),
    )
    op.create_table(
        "app_counters",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("value", BIGINT(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("app_counters")
    op.drop_column("supplier_card_history", "initiator")
    op.drop_column("supplier_card_history", "source")
