"""discovery run stats + found/existing split, supplier meta

Revision ID: c3d7a91f2b84
Revises: b1f54bbde1ca
Create Date: 2026-12-07 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c3d7a91f2b84'
down_revision: Union[str, Sequence[str], None] = 'b1f54bbde1ca'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('discovery_runs', sa.Column('sources_new', sa.Integer(), nullable=False,
                                              server_default='0'))
    op.add_column('discovery_runs', sa.Column('sources_existing', sa.Integer(), nullable=False,
                                              server_default='0'))
    op.add_column('discovery_runs', sa.Column('stats', postgresql.JSONB(), nullable=False,
                                              server_default=sa.text("'{}'::jsonb")))
    op.add_column('suppliers', sa.Column('meta', postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column('suppliers', 'meta')
    op.drop_column('discovery_runs', 'stats')
    op.drop_column('discovery_runs', 'sources_existing')
    op.drop_column('discovery_runs', 'sources_new')
