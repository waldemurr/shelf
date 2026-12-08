from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Category, Source, Supplier, SupplierCategory, SupplierContact


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.lower()).strip()


def _norm_term(name: str) -> str:
    """Normalize a category string for synonym matching (ё→е, punctuation dropped)."""
    s = name.lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


async def match_categories(db: AsyncSession, names: list[str]) -> tuple[list[Category], list[str]]:
    """Map extracted category strings onto existing categories via names/synonyms.

    Returns (matched_categories, unmapped_names). Unmapped strings are never
    dropped — callers persist them on the supplier (meta.unmapped_categories).
    No new Category rows are created here: the taxonomy is seeded data.
    """
    cats = (await db.execute(select(Category))).scalars().all()
    lookup: dict[str, Category] = {}
    for c in cats:
        for variant in [c.name_en, c.name_ru, *(c.synonyms or [])]:
            key = _norm_term(variant)
            if key:
                lookup.setdefault(key, c)
    matched: list[Category] = []
    unmapped: list[str] = []
    seen_ids: set = set()
    for raw in names:
        if not isinstance(raw, str) or not raw.strip():
            continue
        cat = lookup.get(_norm_term(raw))
        if cat is not None:
            if cat.id not in seen_ids:
                seen_ids.add(cat.id)
                matched.append(cat)
        else:
            unmapped.append(raw.strip())
    return matched, unmapped


async def count_supplier_categories(db: AsyncSession, supplier_id) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(SupplierCategory)
            .where(SupplierCategory.supplier_id == supplier_id)
        )
    ).scalar_one()


async def resolve_category_terms(db: AsyncSession, terms: list[str]) -> list[uuid.UUID]:
    """Category ids whose name_en/name_ru/synonyms match any of the terms
    (normalized) — the query-side twin of match_categories."""
    cats = (await db.execute(select(Category))).scalars().all()
    out: list[uuid.UUID] = []
    wanted = {_norm_term(t) for t in terms if t and t.strip()}
    for c in cats:
        variants = {_norm_term(v) for v in [c.name_en, c.name_ru, *(c.synonyms or [])]}
        if variants & wanted and c.id not in out:
            out.append(c.id)
    return out


def _completeness(d: dict) -> float:
    fields = [
        "description",
        "website",
        "region",
        "contacts",
        "categories",
        "price_value",
        "moq_text",
        "delivery_terms",
    ]
    present = sum(1 for f in fields if d.get(f))
    return round(present / len(fields), 2)


def supplier_field_count(data: dict) -> int:
    """How many meaningful supplier fields the extraction produced."""
    fields = [
        "description",
        "website",
        "region",
        "city",
        "contacts",
        "categories",
        "moq_text",
        "delivery_terms",
        "price_value",
    ]
    n = 0
    for f in fields:
        v = data.get(f)
        if isinstance(v, list) and v:
            n += 1
        elif v and not isinstance(v, list):
            n += 1
    return n


async def upsert_supplier_from_extraction(
    db: AsyncSession, data: dict, source_url: str, meta: dict | None = None
) -> Supplier:
    name = (data.get("name") or "").strip()
    if not name:
        raise ValueError("empty supplier name")
    norm = _norm(name)

    existing = (
        (await db.execute(select(Supplier).where(Supplier.normalized_name == norm)))
        .scalars()
        .first()
    )

    if existing is None and data.get("website"):
        existing = (
            (await db.execute(select(Supplier).where(Supplier.website == data["website"])))
            .scalars()
            .first()
        )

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
    existing.meta = {**(existing.meta or {}), **(meta or {}), "partial": bool(data.get("partial"))}
    existing.last_seen_at = datetime.now(UTC)
    await db.flush()

    # contacts: dedupe on (type, value) — re-crawls must not pile up copies
    seen_contacts = set(
        (
            await db.execute(
                select(SupplierContact.type, SupplierContact.value).where(
                    SupplierContact.supplier_id == existing.id
                )
            )
        ).all()
    )
    for c in data.get("contacts") or []:
        if not c.get("value"):
            continue
        key = (c.get("type", "phone"), c["value"])
        if key in seen_contacts:
            continue
        seen_contacts.add(key)
        db.add(SupplierContact(supplier_id=existing.id, type=key[0], value=key[1]))

    # categories: map every extracted string onto the seeded taxonomy via
    # synonyms and attach ALL matches — one supplier may belong to several
    # categories (R2). Unmapped strings are kept on meta.unmapped_categories,
    # never dropped and never silently turned into new taxonomy rows.
    matched, unmapped = await match_categories(db, data.get("categories") or [])
    seen_cats = set(
        (
            await db.execute(
                select(SupplierCategory.category_id).where(
                    SupplierCategory.supplier_id == existing.id
                )
            )
        )
        .scalars()
        .all()
    )
    for cat in matched:
        if cat.id in seen_cats:
            continue
        seen_cats.add(cat.id)
        db.add(SupplierCategory(supplier_id=existing.id, category_id=cat.id))
    if unmapped:
        existing.meta = {**(existing.meta or {}), "unmapped_categories": sorted(set(unmapped))}

    return existing


async def register_discovered_source(
    db: AsyncSession,
    base_url: str,
    adapter_key: str | None = None,
    discovered_from: str | None = None,
) -> Source | None:
    exists = (await db.execute(select(Source).where(Source.base_url == base_url))).scalars().first()
    if exists:
        return None
    src = Source(
        name=base_url,
        base_url=base_url,
        adapter_key=adapter_key,
        kind="discovered",
        discovered_from_url=discovered_from,
        discovered_at=datetime.now(UTC),
    )
    db.add(src)
    await db.flush()
    return src


ENRICH_STAT_KEYS = (
    "suppliers_partial",
    "suppliers_full",
    "second_hop_triggered",
    "second_hop_success",
    "suppliers_multi_category",
    "unmapped_categories",
)


async def record_enrich_stats(run_id: str | None, updates: dict) -> None:
    """Merge enrichment counters into discovery_runs.stats (the enrich task runs
    in a separate job from discovery, so stats are updated in place).

    Values may be numbers (incremented) or dicts (key-wise counter merge, e.g.
    unmapped_categories top-N)."""
    if not run_id:
        return
    updates = {k: v for k, v in updates.items() if k in ENRICH_STAT_KEYS and v}
    if not updates:
        return
    from app.db.models import DiscoveryRun
    from app.db.session import SessionLocal

    async with SessionLocal() as db:
        # row lock: several enrich jobs run concurrently (arq max_jobs=4);
        # without FOR UPDATE their read-modify-write races lose increments.
        run = (
            await db.execute(
                select(DiscoveryRun).where(DiscoveryRun.id == run_id).with_for_update()
            )
        ).scalars().first()
        if run is None:
            return
        stats = dict(run.stats or {})
        for k, v in updates.items():
            if isinstance(v, dict):
                cur = stats.get(k)
                merged = dict(cur) if isinstance(cur, dict) else {}
                for dk, dv in v.items():
                    merged[dk] = merged.get(dk, 0) + dv
                stats[k] = merged
            else:
                stats[k] = stats.get(k, 0) + v
        run.stats = stats
        await db.commit()
