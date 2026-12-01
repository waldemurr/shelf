from __future__ import annotations
from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.models import DiscoveryRun, Source, Supplier, User
from app.db.session import get_db

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/stats")
async def stats(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    suppliers = (await db.execute(select(func.count()).select_from(Supplier))).scalar_one()
    sources = (await db.execute(select(func.count()).select_from(Source))).scalar_one()
    runs = (await db.execute(select(func.count()).select_from(DiscoveryRun))).scalar_one()
    return {"suppliers": suppliers, "sources": sources, "discovery_runs": runs}
