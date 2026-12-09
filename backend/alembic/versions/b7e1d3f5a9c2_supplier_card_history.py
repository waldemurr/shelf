"""R9: supplier card history — append-only audit trail for manager edits.

Revision ID: b7e1d3f5a9c2
Revises: e8b3c5d7f9a1
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b7e1d3f5a9c2"
down_revision: str | sa.Sequence[str] | None = "e8b3c5d7f9a1"
branch_labels: str | sa.Sequence[str] | None = None
depends_on: str | sa.Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "supplier_card_history",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("seq", sa.BigInteger(), sa.Identity(), nullable=False),
        # soft reference (no FK): merge rows must outlive merged-away suppliers
        sa.Column("supplier_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),  # create|update|revert|merge
        sa.Column("snapshot_before", postgresql.JSONB()),
        sa.Column("snapshot_after", postgresql.JSONB()),
        sa.Column("changed_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column(
            "changed_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )
    op.create_index(
        "ix_supplier_card_history_supplier_id", "supplier_card_history", ["supplier_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_supplier_card_history_supplier_id", table_name="supplier_card_history")
    op.drop_table("supplier_card_history")
