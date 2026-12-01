from __future__ import annotations
import re
from datetime import datetime, timezone
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.models import Supplier, SupplierContact, Category, SupplierCategory, Source

def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.lower()).strip()

def _completeness(d: dict) -> float:
    fields = ["description", "website", "region", "contacts", "categories",
              "price_value", "moq_text", "delivery_terms"]
    present = sum(1 for f in fields if d.get(f))
    return round(present / len(fields), 2)

async def upsert_supplier_from_extraction(db: AsyncSession, data: dict, source_url: str) -> Supplier:
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("empty supplier name")
    norm = _norm(name)

    existing = (await db.execute(
        select(Supplier).where(Supplier.normalized_name == norm)
    )).scalars().first()

    if existing is None and data.get("website"):
        existing = (await db.execute(
            select(Supplier).where(Supplier.website == data["website"])
        )).scalars().first()

    if existing is None:
        existing = Supplier(name=name, normalized_name=norm)
        db.add(existing)

    existing.name = name
    existing.description = data.get("description") or existing.description
    existing.website = data.get("website") or existing.website
    existing.source_url = source_url or existing.source_url
    existing.region = data.get("region") or existing.region
    existing.city = data.get("city") or existing.city
    existing.moq_text = data.get("moq_text") or existing.moq_text
    if data.get("price_value") is not None:
        existing.price_value = data["price_value"]
        existing.price_currency = data.get("price_currency")
        existing.price_unit = data.get("price_unit")
    if data.get("certificates"):
        existing.certificates = {"items": data["certificates"]}
    existing.delivery_terms = data.get("delivery_terms") or existing.delivery_terms
    existing.data_completeness = _completeness(data)
    existing.last_seen_at = datetime.now(timezone.utc)
    await db.flush()

    # contacts
    for c in data.get("contacts") or []:
        if not c.get("value"):
            continue
        db.add(SupplierContact(supplier_id=existing.id, type=c.get("type", "phone"), value=c["value"]))

    # categories (name match; create if missing)
    for cat_name in data.get("categories") or []:
        cat = (await db.execute(select(Category).where(Category.name_en == cat_name))).scalars().first()
        if not cat:
            cat = Category(name_en=cat_name, name_ru=cat_name)
            db.add(cat); await db.flush()
        db.add(SupplierCategory(supplier_id=existing.id, category_id=cat.id))

    return existing

async def register_discovered_source(db: AsyncSession, base_url: str, adapter_key: str | None = None,
                                     discovered_from: str | None = None) -> Source | None:
    exists = (await db.execute(select(Source).where(Source.base_url == base_url))).scalars().first()
    if exists:
        return None
    src = Source(
        name=base_url, base_url=base_url, adapter_key=adapter_key,
        kind="discovered", discovered_from_url=discovered_from,
        discovered_at=datetime.now(timezone.utc),
    )
    db.add(src)
    await db.flush()
    return src
