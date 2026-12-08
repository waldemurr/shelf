from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user_optional
from app.api.routers.suppliers import _cards
from app.db.models import Supplier, User
from app.db.session import get_db

router = APIRouter(prefix="/feed", tags=["feed"])


@router.get("")
async def feed(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    user: User | None = Depends(get_current_user_optional),
) -> dict:
    stmt = select(Supplier).order_by(Supplier.created_at.desc())
    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar_one()
    rows = (await db.execute(stmt.offset((page - 1) * page_size).limit(page_size))).scalars().all()
    return {"total": total, "page": page, "items": await _cards(db, list(rows))}
