"""R16: user email verification — email_verified, hashed single-use token,
sent-at timestamp for TTL and resend throttling.

Revision ID: c5d8e9f2a3b4
Revises: a9c4e7b1d2f8
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c5d8e9f2a3b4"
down_revision: str | sa.Sequence[str] | None = "a9c4e7b1d2f8"
branch_labels: str | sa.Sequence[str] | None = None
depends_on: str | sa.Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "email_verified",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    # existing users (created before verification existed) count as verified —
    # they are seeded/managers, not new self-registered accounts
    op.execute("UPDATE users SET email_verified = true WHERE email_verified = false")
    op.add_column(
        "users",
        sa.Column("email_verification_token", sa.String(64), nullable=True),
    )
    op.add_column(
        "users",
        sa.Column(
            "email_verification_sent_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "email_verification_sent_at")
    op.drop_column("users", "email_verification_token")
    op.drop_column("users", "email_verified")
