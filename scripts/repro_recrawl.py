"""Repro for Q-002: calling upsert_supplier_from_extraction twice with the same
extraction dict must not raise IntegrityError on supplier_categories_pkey.

Usage: (docker compose up -d postgres) && \\
  POSTGRES_HOST=localhost POSTGRES_PORT=5432 uv run python scripts/repro_recrawl.py
"""

from __future__ import annotations

import asyncio

from sqlalchemy import select

from app.db.models import Base, Supplier, SupplierCategory
from app.db.session import SessionLocal, engine
from app.workers.pipeline import upsert_supplier_from_extraction

DATA = {
    "name": "Repro Supplier Co",
    "website": "https://repro.example.com",
    "description": "test supplier",
    "region": "RU",
    "contacts": [{"type": "email", "value": "sales@repro.example.com"}],
    "categories": ["Flour"],
}
URL = "https://repro.example.com/about"
NORM = "repro supplier co"


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with SessionLocal() as db:
        # clean slate for this repro
        stale = (
            (await db.execute(select(Supplier).where(Supplier.normalized_name == NORM)))
            .scalars()
            .all()
        )
        for s in stale:
            for sc in (
                (
                    await db.execute(
                        select(SupplierCategory).where(SupplierCategory.supplier_id == s.id)
                    )
                )
                .scalars()
                .all()
            ):
                await db.delete(sc)
            await db.delete(s)
        await db.commit()

        await upsert_supplier_from_extraction(db, DATA, URL)  # first crawl
        await db.commit()
        await upsert_supplier_from_extraction(db, DATA, URL)  # re-crawl: used to raise
        await db.commit()
        print("OK: re-crawl committed without IntegrityError")


if __name__ == "__main__":
    asyncio.run(main())
