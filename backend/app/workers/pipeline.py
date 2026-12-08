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

def supplier_field_count(data: dict) -> int:
    """How many meaningful supplier fields the extraction produced."""
    fields = ["description", "website", "region", "city", "contacts",
              "categories", "moq_text", "delivery_terms", "price_value"]
    n = 0
    for f in fields:
        v = data.get(f)
        if isinstance(v, list) and v:
            n += 1
        elif v and not isinstance(v, list):
            n += 1
    return n

async def upsert_supplier_from_extraction(db: AsyncSession, data: dict, source_url: str,
                                          meta: dict | None = None) -> Supplier:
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
    # enrichment bookkeeping: partial-card flag, second-hop url, source notes
    existing.meta = {**(existing.meta or {}), **(meta or {}),
                     "partial": bool(data.get("partial"))}
    existing.last_seen_at = datetime.now(timezone.utc)
    await db.flush()

    # contacts: dedupe on (type, value) — re-crawls must not pile up copies
    seen_contacts = set((await db.execute(
        select(SupplierContact.type, SupplierContact.value)
        .where(SupplierContact.supplier_id == existing.id)
    )).all())
    for c in data.get("contacts") or []:
        if not c.get("value"):
            continue
        key = (c.get("type", "phone"), c["value"])
        if key in seen_contacts:
            continue
        seen_contacts.add(key)
        db.add(SupplierContact(supplier_id=existing.id, type=key[0], value=key[1]))

    # categories (name match; create if missing); dedupe on the composite PK —
    # a re-crawl of the same supplier would otherwise raise IntegrityError.
    seen_cats = set((await db.execute(
        select(SupplierCategory.category_id).where(SupplierCategory.supplier_id == existing.id)
    )).scalars().all())
    for cat_name in data.get("categories") or []:
        cat = (await db.execute(select(Category).where(Category.name_en == cat_name))).scalars().first()
        if not cat:
            cat = Category(name_en=cat_name, name_ru=cat_name)
            db.add(cat); await db.flush()
        if cat.id in seen_cats:
            continue
        seen_cats.add(cat.id)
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


ENRICH_STAT_KEYS = (
    "suppliers_partial", "suppliers_full", "second_hop_triggered", "second_hop_success",
)


async def record_enrich_stats(run_id: str | None, updates: dict) -> None:
    """Merge enrichment counters into discovery_runs.stats (the enrich task runs
    in a separate job from discovery, so stats are updated in place)."""
    if not run_id:
        return
    updates = {k: v for k, v in updates.items() if k in ENRICH_STAT_KEYS and v}
    if not updates:
        return
    from app.db.models import DiscoveryRun
    from app.db.session import SessionLocal
    async with SessionLocal() as db:
        run = await db.get(DiscoveryRun, run_id)
        if run is None:
            return
        stats = dict(run.stats or {})
        for k, v in updates.items():
            stats[k] = stats.get(k, 0) + v
        run.stats = stats
        await db.commit()
