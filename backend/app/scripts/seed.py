"""Load curated seed data. Idempotent: upserts by normalized_name."""

from __future__ import annotations

import asyncio
import csv
import re
from pathlib import Path

from sqlalchemy import select

from app.core.config import settings
from app.db.models import Category, Supplier, SupplierContact
from app.db.session import SessionLocal


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.lower()).strip()


async def load_categories(db):
    path = Path(settings.SEED_CATEGORIES_PATH)
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            synonyms = (row.get("synonyms") or "").split("|") if row.get("synonyms") else None
            exists = (
                (await db.execute(select(Category).where(Category.name_en == row["name_en"])))
                .scalars()
                .first()
            )
            if not exists:
                db.add(Category(name_en=row["name_en"], name_ru=row["name_ru"], synonyms=synonyms))
            elif synonyms != (exists.synonyms or None):
                # taxonomy grew: refresh synonyms so R2 synonym matching sees them
                exists.synonyms = synonyms
    await db.commit()


async def load_suppliers(db):
    path = Path(settings.SEED_SUPPLIERS_PATH)
    if not path.exists():
        return
    with path.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            name = row["name"].strip()
            norm = _norm(name)
            s = (
                (await db.execute(select(Supplier).where(Supplier.normalized_name == norm)))
                .scalars()
                .first()
            )
            if not s:
                s = Supplier(name=name, normalized_name=norm)
                db.add(s)
                await db.flush()
            s.region = row.get("region") or s.region
            s.city = row.get("city") or s.city
            s.website = row.get("website") or s.website
            s.source_url = row.get("source_url") or s.source_url
            s.description = row.get("description") or s.description
            s.moq_text = row.get("moq_text") or s.moq_text
            s.delivery_terms = row.get("delivery_terms") or s.delivery_terms
            if row.get("price_value"):
                s.price_value = float(row["price_value"])
                s.price_currency = row.get("price_currency") or "RUB"
                s.price_unit = row.get("price_unit")
            s.data_completeness = 0.5
            existing_contacts = set(
                (
                    await db.execute(
                        select(SupplierContact.type, SupplierContact.value).where(
                            SupplierContact.supplier_id == s.id
                        )
                    )
                ).all()
            )
            for ctype, value in (("phone", row.get("phone")), ("email", row.get("email"))):
                if value and (ctype, value) not in existing_contacts:
                    db.add(SupplierContact(supplier_id=s.id, type=ctype, value=value))
    await db.commit()


async def main():
    async with SessionLocal() as db:
        await load_categories(db)
        await load_suppliers(db)


if __name__ == "__main__":
    asyncio.run(main())
