"""R17: buyer discovery requests — queued for manager/admin approval.

Revision ID: e1a3f5b7c8d9
Revises: d9e2c4a6f1b7
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e1a3f5b7c8d9"
down_revision: str | sa.Sequence[str] | None = "d9e2c4a6f1b7"
branch_labels: str | sa.Sequence[str] | None = None
depends_on: str | sa.Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "discovery_requests",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("query", sa.String(512), nullable=False),
        sa.Column("region", sa.String(128), nullable=True),
        sa.Column("rationale", sa.Text(), nullable=True),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("review_note", sa.Text(), nullable=True),
        sa.Column("reviewed_by", UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("run_id", UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index(
        "ix_discovery_requests_user", "discovery_requests", ["user_id"]
    )
    op.create_index(
        "ix_discovery_requests_status", "discovery_requests", ["status"]
    )


def downgrade() -> None:
    op.drop_index("ix_discovery_requests_status", table_name="discovery_requests")
    op.drop_index("ix_discovery_requests_user", table_name="discovery_requests")
    op.drop_table("discovery_requests")
