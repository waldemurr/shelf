"""R7: contacts are a team with roles (person, role, department, primary,
source url); location_id is nullable now, its FK lands with supplier_locations (R1).

Revision ID: d4e8f2a1c7b9
Revises: c3d7a91f2b84
Create Date: 2026-12-08 09:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'd4e8f2a1c7b9'
down_revision: Union[str, Sequence[str], None] = 'c3d7a91f2b84'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column('supplier_contacts', sa.Column('person_name', sa.Text(), nullable=True))
    op.add_column('supplier_contacts', sa.Column('role', sa.Text(), nullable=True))
    op.add_column('supplier_contacts', sa.Column('department', sa.Text(), nullable=True))
    op.add_column('supplier_contacts', sa.Column('is_primary', sa.Boolean(), nullable=False,
                                                 server_default=sa.text('false')))
    op.add_column('supplier_contacts', sa.Column('source_url', sa.Text(), nullable=True))
    # bare column for now: supplier_locations is created by the R1 migration,
    # which also adds the FK constraint.
    op.add_column('supplier_contacts', sa.Column('location_id', UUID(as_uuid=True),
                                                 nullable=True))
    op.create_index('ix_supplier_contacts_role', 'supplier_contacts', ['role'],
                    postgresql_where=sa.text('role is not null'))


def downgrade() -> None:
    op.drop_index('ix_supplier_contacts_role', table_name='supplier_contacts')
    op.drop_column('supplier_contacts', 'location_id')
    op.drop_column('supplier_contacts', 'source_url')
    op.drop_column('supplier_contacts', 'is_primary')
    op.drop_column('supplier_contacts', 'department')
    op.drop_column('supplier_contacts', 'role')
    op.drop_column('supplier_contacts', 'person_name')
