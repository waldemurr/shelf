"""R1: supplier_locations (branches under one supplier card) + contact FK.

suppliers.region/city stay the HQ for backward compatibility; the primary
location is mirrored there on write.

Revision ID: f6a9b3c2d1e0
Revises: d4e8f2a1c7b9
Create Date: 2026-12-08 10:00:00.000000
"""
from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'f6a9b3c2d1e0'
down_revision: Union[str, Sequence[str], None] = 'd4e8f2a1c7b9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'supplier_locations',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column('supplier_id', postgresql.UUID(as_uuid=True),
                  sa.ForeignKey('suppliers.id'), nullable=False, index=True),
        sa.Column('kind', sa.String(16), nullable=False, server_default='branch'),
        sa.Column('country', sa.String(64), nullable=True),
        sa.Column('region', sa.String(128), nullable=True),
        sa.Column('city', sa.String(128), nullable=True),
        sa.Column('address', sa.Text(), nullable=True),
        sa.Column('phone', sa.String(64), nullable=True),
        sa.Column('email', sa.String(128), nullable=True),
        sa.Column('operating_regions', postgresql.ARRAY(sa.String()), nullable=True),
        sa.Column('is_primary', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('meta', postgresql.JSONB(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now()),
    )
    op.create_index('ix_supplier_locations_region', 'supplier_locations', ['region'])
    # R7 promised this FK: contacts may attach to a branch
    op.create_foreign_key(
        'fk_supplier_contacts_location_id', 'supplier_contacts',
        'supplier_locations', ['location_id'], ['id'],
    )


def downgrade() -> None:
    op.drop_constraint('fk_supplier_contacts_location_id', 'supplier_contacts', type_='foreignkey')
    op.drop_index('ix_supplier_locations_region', table_name='supplier_locations')
    op.drop_table('supplier_locations')
