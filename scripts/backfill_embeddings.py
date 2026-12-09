"""Backfill supplier card embeddings for hybrid search (Q-016).

Embeds every supplier (text = name + description + category names) in batches
and writes suppliers.embedding. Idempotent: by default only rows WITHOUT an
embedding are processed; --reembed forces all rows (use after an embedder
model/dim change).

Run from the repo root against the compose stack:

    POSTGRES_HOST=localhost POSTGRES_PORT=8500 \\
        uv run python scripts/backfill_embeddings.py [--batch-size 64] [--limit N] [--reembed]

Requires EMBEDDER_BASE_URL (e.g. http://localhost:8007/v1) and
SEMANTIC_SEARCH_ENABLED=true; exits non-zero when the embedder is unreachable
so cron/orchestrators notice.
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.embeddings import EmbedderError, embedder
from app.core.config import settings
from app.db.models import Category, Supplier, SupplierCategory
from app.db.session import SessionLocal
from app.services.search import supplier_embedding_text


async def _category_names(db: AsyncSession, supplier_ids: list) -> dict:
    rows = (
        await db.execute(
            select(SupplierCategory.supplier_id, Category.name_ru, Category.name_en)
            .join(Category, Category.id == SupplierCategory.category_id)
            .where(SupplierCategory.supplier_id.in_(supplier_ids))
            .order_by(Category.name_ru)
        )
    ).all()
    out: dict = {}
    for sid, name_ru, name_en in rows:
        out.setdefault(sid, [])
        for n in (name_ru, name_en):
            if n:
                out[sid].append(n)
    return out


async def backfill(
    db: AsyncSession, *, batch_size: int, limit: int | None = None, reembed: bool = False
) -> int:
    """Embed supplier cards in batches; returns how many were embedded.
    Takes the session so tests can run it against the scratch database."""
    stmt = select(Supplier).order_by(Supplier.created_at)
    if not reembed:
        stmt = stmt.where(Supplier.embedding.is_(None))
    if limit:
        stmt = stmt.limit(limit)
    suppliers = (await db.execute(stmt)).scalars().all()
    if not suppliers:
        print("nothing to embed (all cards have embeddings or table empty)")
        return 0
    print(f"embedding {len(suppliers)} supplier cards (batch={batch_size})...")

    done = 0
    for i in range(0, len(suppliers), batch_size):
        batch = suppliers[i : i + batch_size]
        cats = await _category_names(db, [s.id for s in batch])
        texts = [
            supplier_embedding_text(s.name, s.description, cats.get(s.id) or [])
            for s in batch
        ]
        vectors = await embedder.embed(texts)
        for s, vec in zip(batch, vectors, strict=True):
            s.embedding = vec
        await db.commit()
        done += len(batch)
        print(f"  {done}/{len(suppliers)} embedded")
    return done


async def main_async() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-size", type=int, default=settings.EMBEDDER_BATCH_SIZE)
    parser.add_argument("--limit", type=int, default=None, help="embed at most N cards")
    parser.add_argument(
        "--reembed", action="store_true", help="re-embed ALL cards, not just NULL rows"
    )
    args = parser.parse_args()

    # fail fast with a clear message when the embedder is down
    try:
        await embedder.embed_one("probe")
    except EmbedderError as e:
        print(f"ERROR: embedder unavailable ({e}); nothing was embedded", file=sys.stderr)
        return 1
    async with SessionLocal() as db:
        n = await backfill(db, batch_size=args.batch_size, limit=args.limit, reembed=args.reembed)
    print(f"done: {n} cards embedded")
    return 0


def main() -> int:
    return asyncio.run(main_async())


if __name__ == "__main__":
    raise SystemExit(main())
