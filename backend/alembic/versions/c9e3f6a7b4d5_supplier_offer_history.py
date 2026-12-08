"""R3: supplier_offer_history — append-only audit trail with before/after
snapshots, attribution and revert linkage. History survives offer deletion
(offer_id is a plain indexed column, no FK cascade).

Revision ID: c9e3f6a7b4d5
Revises: b8d2e5f6a3c4
Create Date: 2026-12-08 12:10:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c9e3f6a7b4d5'
down_revision: Union[str, Sequence[str], None] = 'b8d2e5f6a3c4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'supplier_offer_history',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        # monotonic per-table sequence: several history rows can share one
        # changed_at (same transaction), so ordering needs a real sequence.
        sa.Column('seq', sa.BigInteger(), sa.Identity(), nullable=False, unique=True),
        sa.Column('offer_id', postgresql.UUID(as_uuid=True), nullable=False, index=True),
        sa.Column('snapshot_before', postgresql.JSONB(), nullable=True),
        sa.Column('snapshot_after', postgresql.JSONB(), nullable=True),
        sa.Column('action', sa.String(16), nullable=False),
        sa.Column('reverted_from_history_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('changed_by', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id'), nullable=True),
        sa.Column('changed_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table('supplier_offer_history')
