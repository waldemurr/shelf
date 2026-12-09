from __future__ import annotations

import uuid
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_optional
from app.db.models import (
    Category,
    SearchEvent,
    Supplier,
    SupplierCategory,
    SupplierContact,
    SupplierLocation,
)
from app.db.session import get_db
from app.workers.pipeline import resolve_category_terms

router = APIRouter(prefix="/suppliers", tags=["suppliers"])


async def _cards(db: AsyncSession, suppliers: list[Supplier]) -> list[dict]:
    """Base cards with batched categories[] and locations_count (no N+1)."""
    cats: dict[UUID, list[dict]] = {}
    locs_count: dict[UUID, int] = {}
    if suppliers:
        ids = [s.id for s in suppliers]
        rows = (
            await db.execute(
                select(SupplierCategory.supplier_id, Category.name_en, Category.name_ru)
                .join(Category, Category.id == SupplierCategory.category_id)
                .where(SupplierCategory.supplier_id.in_(ids))
                .order_by(Category.name_ru)
            )
        ).all()
        for sid, name_en, name_ru in rows:
            cats.setdefault(sid, []).append({"name_en": name_en, "name_ru": name_ru})
        loc_rows = (
            await db.execute(
                select(SupplierLocation.supplier_id, func.count())
                .where(SupplierLocation.supplier_id.in_(ids))
                .group_by(SupplierLocation.supplier_id)
            )
        ).all()
        locs_count = {sid: n for sid, n in loc_rows}
    return [
        {**_card(s), "categories": cats.get(s.id, []), "locations_count": locs_count.get(s.id, 0)}
        for s in suppliers
    ]


@router.get("")
async def list_suppliers(
    q: str | None = None,
    category: str | None = None,
    region: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user=Depends(get_current_user_optional),
):
    stmt = select(Supplier)
    rank_matched = None
    if category:
        # R2: match on names AND synonyms (the same mapping the extractor uses)
        cat_ids = await resolve_category_terms(db, [category])
        matched = select(SupplierCategory.supplier_id).where(
            SupplierCategory.category_id.in_(cat_ids or [uuid.UUID(int=0)])
        )
        if q:
            # R2 product rule: a supplier is kept even when only some of its
            # categories match the query — matching ones rank first, nobody
            # is filtered out (the point is to never re-search a supplier).
            rank_matched = matched
        else:
            # category-only browse stays an explicit filter.
            stmt = stmt.where(Supplier.id.in_(matched))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Supplier.name.ilike(like), Supplier.description.ilike(like)))
    if region:
        # R1: a region matches the supplier HQ *or* any branch location; branch
        # cities count too (real data puts "Сочи" in city, not region)
        branch_hit = select(SupplierLocation.supplier_id).where(
            or_(SupplierLocation.region == region, SupplierLocation.city == region)
        )
        stmt = stmt.where(
            or_(
                Supplier.region == region,
                Supplier.city == region,
                Supplier.id.in_(branch_hit),
            )
        )

    order = []
    if rank_matched is not None:
        order.append(case((Supplier.id.in_(rank_matched), 0), else_=1))
    order += [Supplier.data_completeness.desc().nullslast(), Supplier.created_at.desc()]

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (
        (await db.execute(stmt.order_by(*order).offset((page - 1) * page_size).limit(page_size)))
        .scalars()
        .all()
    )

    db.add(
        SearchEvent(
            user_id=user.id if user else None,
            query=q,
            filters={"category": category, "region": region},
            result_count=total,
        )
    )
    await db.commit()

    return {"total": total, "page": page, "items": await _cards(db, list(rows))}


def _card(s: Supplier) -> dict:
    return {
        "id": str(s.id),
        "name": s.name,
        "region": s.region,
        "city": s.city,
        "website": s.website,
        "description": s.description,
        "price_value": float(s.price_value) if s.price_value is not None else None,
        "price_currency": s.price_currency,
        "price_unit": s.price_unit,
        "moq_text": s.moq_text,
        "data_completeness": float(s.data_completeness or 0),
        "source_url": s.source_url,
    }


@router.get("/{supplier_id}")
async def get_supplier(supplier_id: UUID, db: AsyncSession = Depends(get_db)):
    s = await db.get(Supplier, supplier_id)
    if not s:
        raise HTTPException(404, "not found")
    contacts = (
        (
            await db.execute(
                select(SupplierContact)
                .where(SupplierContact.supplier_id == s.id)
                .order_by(SupplierContact.is_primary.desc(), SupplierContact.id)
            )
        )
        .scalars()
        .all()
    )
    cats = (
        (
            await db.execute(
                select(Category)
                .join(SupplierCategory, SupplierCategory.category_id == Category.id)
                .where(SupplierCategory.supplier_id == s.id)
                .order_by(Category.name_ru)
            )
        )
        .scalars()
        .all()
    )
    locations = (
        (
            await db.execute(
                select(SupplierLocation)
                .where(SupplierLocation.supplier_id == s.id)
                .order_by(SupplierLocation.is_primary.desc(), SupplierLocation.created_at)
            )
        )
        .scalars()
        .all()
    )
    return {
        **_card(s),
        "operating_regions": s.operating_regions,  # R9: shown/edited by managers
        "categories": [{"name_en": c.name_en, "name_ru": c.name_ru} for c in cats],
        # R1: one supplier card, N locations; each with its own contacts
        "locations": [
            {
                "id": str(l.id),
                "kind": l.kind,
                "country": l.country,
                "region": l.region,
                "city": l.city,
                "address": l.address,
                "phone": l.phone,
                "email": l.email,
                "operating_regions": l.operating_regions,
                "is_primary": l.is_primary,
            }
            for l in locations
        ],
        # R7: a team with roles; location_id NULL = supplier-level (HQ) contact
        "contacts": [
            {
                "id": str(c.id),  # R9: needed for the manager contact editor
                "type": c.type,
                "value": c.value,
                "person_name": c.person_name,
                "role": c.role,
                "department": c.department,
                "is_primary": c.is_primary,
                "location_id": str(c.location_id) if c.location_id else None,
                "source_url": c.source_url,
                "is_verified": c.is_verified,
            }
            for c in contacts
        ],
        "certificates": s.certificates,
        "delivery_terms": s.delivery_terms,
    }
