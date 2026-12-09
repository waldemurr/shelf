from __future__ import annotations

import logging
import re
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import (
    Category,
    Source,
    Supplier,
    SupplierCategory,
    SupplierContact,
    SupplierLocation,
)

logger = logging.getLogger(__name__)


def _norm(name: str) -> str:
    return re.sub(r"\s+", " ", name.lower()).strip()


def _norm_term(name: str) -> str:
    """Normalize a category string for synonym matching (ё→е, punctuation dropped)."""
    s = name.lower().replace("ё", "е")
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()

_PRIMARY_ROLE_TOKENS = ("продаж", "менеджер", "sales", "снабжен", "закуп")

def _mark_primary_contact(contacts: list[SupplierContact]) -> None:
    """Flag one primary contact per supplier: prefer a sales/manager line;
    keep any explicitly primary row; fall back to the first contact."""
    primary = next(
        (c for c in contacts if c.role
         and any(t in c.role.lower() for t in _PRIMARY_ROLE_TOKENS)),
        None,
    )
    if primary is None:
        primary = next((c for c in contacts if c.is_primary), None)
    if primary is None and contacts:
        primary = sorted(contacts, key=lambda c: c.id)[0]
    for c in contacts:
        c.is_primary = c is primary

async def count_role_contacts(db: AsyncSession, supplier_id) -> int:
    """Contacts with a parsed role (R7 stat contacts_with_role)."""
    return (await db.execute(
        select(func.count()).select_from(SupplierContact)
        .where(SupplierContact.supplier_id == supplier_id,
               SupplierContact.role.is_not(None))
    )).scalar_one()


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


def domain_of(url: str | None) -> str | None:
    """Registrable-ish host of a URL / bare domain, None when unparsable."""
    if not url:
        return None
    host = url.strip().lower()
    if "//" in host:
        from urllib.parse import urlsplit

        host = urlsplit(host).hostname or ""
    host = host.split("/")[0].split(":")[0]
    if host.startswith("www."):
        host = host[4:]
    return host or None


async def _find_same_brand_supplier(db: AsyncSession, name: str, domain: str | None) -> Supplier | None:
    """R1 dedup tie-break: the same domain / same normalized brand across two
    discovered pages is ONE supplier with several locations — but different
    legal entities (different domains AND different brand names) never merge.
    """
    if not domain:
        return None
    candidates = (
        (await db.execute(select(Supplier).where(Supplier.website.is_not(None)))).scalars().all()
    )
    norm = _norm(name)
    brand_prefix = " ".join(norm.split()[:2])
    for c in candidates:
        if domain_of(c.website) != domain and domain_of(c.source_url) != domain:
            continue
        cn = c.normalized_name or _norm(c.name)
        c_prefix = " ".join(cn.split()[:2])
        if norm.startswith(cn) or cn.startswith(norm) or brand_prefix == c_prefix:
            return c
    return None


async def count_supplier_locations(db: AsyncSession, supplier_id) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(SupplierLocation)
            .where(SupplierLocation.supplier_id == supplier_id)
        )
    ).scalar_one()


async def _upsert_locations(
    db: AsyncSession, supplier: Supplier, locs: list
) -> dict[str, SupplierLocation]:
    """Persist extracted locations under one supplier card; return a map
    normalized-city -> location so contacts can attach to branches."""
    existing_locs = (
        (
            await db.execute(
                select(SupplierLocation).where(SupplierLocation.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )

    def _key(region: str | None, city: str | None, address: str | None) -> tuple:
        return (_norm_term(region or ""), _norm_term(city or ""), _norm_term((address or "")[:100]))

    by_key = {(_key(l.region, l.city, l.address)): l for l in existing_locs}
    city_map: dict[str, SupplierLocation] = {_norm_term(l.city or ""): l for l in existing_locs if l.city}
    order: list[SupplierLocation] = []
    for raw in locs:
        if not isinstance(raw, dict):
            continue
        region, city = raw.get("region") or None, raw.get("city") or None
        address = raw.get("address") or None
        key = _key(region, city, address)
        row = by_key.get(key)
        if row is None:
            row = SupplierLocation(
                supplier_id=supplier.id,
                kind=(raw.get("kind") or "branch")[:16],
                country=raw.get("country") or None,
                region=region,
                city=city,
                address=address,
                phone=raw.get("phone") or None,
                email=raw.get("email") or None,
                operating_regions=raw.get("operating_regions") or None,
            )
            db.add(row)
            by_key[key] = row
            order.append(row)
        else:
            # fill gaps on a re-crawl; never blank out what is already there
            row.kind = row.kind or (raw.get("kind") or "branch")
            row.country = raw.get("country") or row.country
            row.region = region or row.region
            row.city = city or row.city
            row.address = address or row.address
            row.phone = raw.get("phone") or row.phone
            row.email = raw.get("email") or row.email
        if city:
            city_map.setdefault(_norm_term(city), row)
    await db.flush()  # ids exist for contact attachment below

    # exactly one primary: an explicit hq wins, else keep the existing primary,
    # else the first location this supplier got
    all_locs = (
        (
            await db.execute(
                select(SupplierLocation).where(SupplierLocation.supplier_id == supplier.id)
            )
        )
        .scalars()
        .all()
    )
    primary = next((l for l in all_locs if l.kind == "hq"), None)
    if primary is None:
        primary = next((l for l in all_locs if l.is_primary), None)
    if primary is None:
        primary = order[0] if order else (all_locs[0] if all_locs else None)
    for l in all_locs:
        l.is_primary = l is primary
    if primary is not None:
        # mirror the primary location onto the supplier (HQ for backward compat)
        supplier.region = primary.region or supplier.region
        supplier.city = primary.city or supplier.city
    return city_map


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
        # R1 dedup tie-break: same domain + same brand = one supplier, many
        # locations; different legal entities never merge.
        existing = await _find_same_brand_supplier(
            db, name, domain_of(data.get("website") or source_url)
        )

    if existing is None:
        existing = Supplier(name=name, normalized_name=norm)
        db.add(existing)

    # a merged multi-location card keeps the cleanest brand name (an HQ page's
    # "ООО «АгроТрейд»" beats a branch page's "АгроТрейд — Липецк")
    if existing.name and _norm(name) != _norm(existing.name):
        existing.name = min(name, existing.name, key=len)
    else:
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

    # locations first (R1): the city map lets contacts attach to their branch
    city_map = await _upsert_locations(db, existing, data.get("locations") or [])

    # contacts: a team with roles (R7). Dedupe on (type, value) — re-crawls must
    # not pile up copies — but DO enrich an existing row when a later extraction
    # shows the person/role/department the earlier one missed. location_id
    # attaches a contact to a branch (R1); NULL means supplier-level.
    existing_contacts = (
        await db.execute(select(SupplierContact).where(SupplierContact.supplier_id == existing.id))
    ).scalars().all()
    by_key = {(c.type, c.value): c for c in existing_contacts}

    def _richness(c: dict) -> int:
        return sum(1 for f in ("person_name", "role", "department") if c.get(f))

    # models sometimes repeat the same (type, value) per department — keep the
    # richest variant of each key before writing anything.
    richest: dict[tuple[str, str], dict] = {}
    for c in data.get("contacts") or []:
        if not c.get("value"):
            continue
        key = (c.get("type") or "phone", str(c["value"]).strip())
        cur = richest.get(key)
        if cur is None or _richness(c) > _richness(cur):
            richest[key] = c
    for key, c in richest.items():
        fields = dict(
            person_name=(c.get("person_name") or None),
            role=(c.get("role") or None),
            department=(c.get("department") or None),
            source_url=source_url or None,
        )
        row = by_key.get(key)
        # R1: a contact tied to a branch city attaches to that location row;
        # an explicit location_id (manual callers) passes through otherwise
        contact_city = _norm_term(c.get("city") or "")
        loc = city_map.get(contact_city) if contact_city else None
        loc_id = loc.id if loc is not None else (c.get("location_id") or None)
        if row is not None:
            for f, v in fields.items():
                setattr(row, f, v or getattr(row, f))
            if loc is not None:
                row.location_id = loc.id
            elif not row.location_id and c.get("location_id"):
                row.location_id = c["location_id"]
        else:
            db.add(SupplierContact(supplier_id=existing.id, type=key[0], value=key[1],
                                   location_id=loc_id, **fields))
    # primary contact: the sales/manager line if present, else the first one
    contacts_now = (
        await db.execute(select(SupplierContact).where(SupplierContact.supplier_id == existing.id))
    ).scalars().all()
    _mark_primary_contact(contacts_now)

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

    # Q-016: embed the card for hybrid search in the same transaction. The
    # hook no-ops when SEMANTIC_SEARCH_ENABLED is off and NEVER raises — an
    # embedder outage leaves the card lexical instead of failing the crawl.
    try:
        from app.services.search import maybe_embed_supplier

        await maybe_embed_supplier(db, existing)
    except Exception as e:  # even a non-Embedder bug must not break ingestion
        logger.warning("pipeline: supplier embedding hook failed (ignored): %s", e)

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
    "contacts_with_role",
    "suppliers_with_multiple_locations",
    "llm_enrich",
    # qwen4 config matrix: structured-output quality counters (merged from
    # crawl-plan and enrich jobs; discovery's own share lives in stats.llm)
    "malformed_json",
    "tool_call_schema_failures",
    "llm_crawl",
    # R6A crawl plan (merged from the crawl jobs)
    "crawl_pages_fetched",
    "crawl_batches",
    "crawl_batch_fallbacks",
    "crawl_extractions",
    # R6B subagent crawler (merged from the isolated crawl jobs)
    "subagent_iterations",
    "subagent_pages_fetched",
    "subagent_browser_renders",
    "subagent_planner_calls",
    "subagent_planner_fallbacks",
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
