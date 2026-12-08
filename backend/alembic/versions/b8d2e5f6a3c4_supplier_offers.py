"""R3: supplier_offers — manual offers with price tiers, MOQ, capacity,
freshness dates and attribution.

Revision ID: b8d2e5f6a3c4
Revises: a7c1d4e5f2b3
Create Date: 2026-12-08 12:05:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b8d2e5f6a3c4'
down_revision: Union[str, Sequence[str], None] = 'a7c1d4e5f2b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'supplier_offers',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('supplier_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('suppliers.id'), nullable=False, index=True),
        sa.Column('location_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('supplier_locations.id'), nullable=True),
        sa.Column('category_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('categories.id'), nullable=True),
        sa.Column('price_tiers', postgresql.JSONB(), nullable=True),
        sa.Column('moq_min', sa.Numeric(14, 2), nullable=True),
        sa.Column('moq_max', sa.Numeric(14, 2), nullable=True),
        sa.Column('moq_unit', sa.String(64), nullable=True),
        sa.Column('capacity_value', sa.Numeric(14, 2), nullable=True),
        sa.Column('capacity_period', sa.String(32), nullable=True),
        sa.Column('valid_from', sa.DateTime(timezone=True), nullable=True),
        sa.Column('valid_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('source', sa.String(16), nullable=False, server_default='manual_call'),
        sa.Column('recorded_at', sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
        sa.Column('recorded_by', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('users.id'), nullable=True),
        sa.Column('confidence', sa.Numeric(3, 2), nullable=True),
        sa.Column('notes', sa.Text(), nullable=True),
        sa.Column('meta', postgresql.JSONB(), nullable=True),
        sa.Column('is_deleted', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table('supplier_offers')
