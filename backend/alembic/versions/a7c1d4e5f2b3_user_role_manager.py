"""R3: manager role on users (buyer default).

Revision ID: a7c1d4e5f2b3
Revises: f6a9b3c2d1e0
Create Date: 2026-12-08 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 'a7c1d4e5f2b3'
down_revision: Union[str, Sequence[str], None] = 'f6a9b3c2d1e0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('users', sa.Column('role', sa.String(16), nullable=False,
                                     server_default='buyer'))


def downgrade() -> None:
    op.drop_column('users', 'role')
