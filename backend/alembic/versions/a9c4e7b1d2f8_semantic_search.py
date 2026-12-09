"""Q-016: hybrid search — pgvector embedding column + generated tsvector +
trgm/tsvector GIN indexes (the README/tech_spec search contract, now real).

Revision ID: a9c4e7b1d2f8
Revises: b7e1d3f5a9c2
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "a9c4e7b1d2f8"
down_revision: str | sa.Sequence[str] | None = "b7e1d3f5a9c2"
branch_labels: str | sa.Sequence[str] | None = None
depends_on: str | sa.Sequence[str] | None = None


def upgrade() -> None:
    # vector: pgvector/pgvector:pg18 image (compose); pg_trgm: built-in contrib
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    op.execute("ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS embedding vector(1024)")
    # lexical arm beyond bare ILIKE: russian stemming matches morphology
    # ("торт" -> "торты", "кондитерские изделия" -> "кондитерских изделий").
    # to_tsvector(regconfig, text) is IMMUTABLE, so a STORED generated column
    # is allowed; same expression lives on the ORM model (search_text).
    op.execute(
        "ALTER TABLE suppliers ADD COLUMN IF NOT EXISTS search_text tsvector "
        "GENERATED ALWAYS AS (to_tsvector('russian', coalesce(name, '') || ' ' || "
        "coalesce(description, ''))) STORED"
    )
    # HNSW over cosine distance: ORDER BY embedding <=> :qvec (Q-016 semantic arm)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_suppliers_embedding_hnsw "
        "ON suppliers USING hnsw (embedding vector_cosine_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_suppliers_search_text "
        "ON suppliers USING gin (search_text)"
    )
    # trgm GINs make the ILIKE fallback arm fast too (the docs' pg_trgm claim)
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_suppliers_name_trgm "
        "ON suppliers USING gin (name gin_trgm_ops)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_suppliers_description_trgm "
        "ON suppliers USING gin (description gin_trgm_ops)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_suppliers_description_trgm")
    op.execute("DROP INDEX IF EXISTS ix_suppliers_name_trgm")
    op.execute("DROP INDEX IF EXISTS ix_suppliers_search_text")
    op.execute("DROP INDEX IF EXISTS ix_suppliers_embedding_hnsw")
    op.execute("ALTER TABLE suppliers DROP COLUMN IF EXISTS search_text")
    op.execute("ALTER TABLE suppliers DROP COLUMN IF EXISTS embedding")
    # extensions stay installed: they are cluster-shared contrib modules
