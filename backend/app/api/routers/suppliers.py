from __future__ import annotations
from uuid import UUID
from fastapi import APIRouter, Depends, Query, HTTPException
from sqlalchemy import select, func, or_, text
from sqlalchemy.ext.asyncio import AsyncSession
from app.db.session import get_db
from app.db.models import Supplier, SupplierContact, SupplierCategory, Category, SearchEvent
from app.api.deps import get_current_user_optional

router = APIRouter(prefix="/suppliers", tags=["suppliers"])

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
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(Supplier.name.ilike(like), Supplier.description.ilike(like)))
    if region:
        stmt = stmt.where(Supplier.region == region)
    if category:
        stmt = stmt.join(SupplierCategory, SupplierCategory.supplier_id == Supplier.id) \
                   .join(Category, Category.id == SupplierCategory.category_id) \
                   .where(or_(Category.name_en == category, Category.name_ru == category))

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(
        stmt.order_by(Supplier.data_completeness.desc().nullslast(), Supplier.created_at.desc())
            .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()

    db.add(SearchEvent(user_id=user.id if user else None, query=q,
                       filters={"category": category, "region": region}, result_count=total))
    await db.commit()

    return {"total": total, "page": page, "items": [_card(s) for s in rows]}

def _card(s: Supplier) -> dict:
    return {
        "id": str(s.id), "name": s.name, "region": s.region, "city": s.city,
        "website": s.website, "description": s.description,
        "price_value": float(s.price_value) if s.price_value is not None else None,
        "price_currency": s.price_currency, "price_unit": s.price_unit,
        "moq_text": s.moq_text, "data_completeness": float(s.data_completeness or 0),
        "source_url": s.source_url,
    }

@router.get("/{supplier_id}")
async def get_supplier(supplier_id: UUID, db: AsyncSession = Depends(get_db)):
    s = await db.get(Supplier, supplier_id)
    if not s:
        raise HTTPException(404, "not found")
    contacts = (await db.execute(select(SupplierContact).where(SupplierContact.supplier_id == s.id))).scalars().all()
    return {**_card(s),
            "contacts": [{"type": c.type, "value": c.value, "is_verified": c.is_verified} for c in contacts],
            "certificates": s.certificates, "delivery_terms": s.delivery_terms}
