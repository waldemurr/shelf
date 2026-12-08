from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db.models import DiscoveryRun
from app.db.session import get_db
from app.queue.redis_arq import queue
from app.queue.topics import DISCOVER_REQUESTS

router = APIRouter(prefix="/discover", tags=["discover"])


class DiscoverIn(BaseModel):
    query: str
    region: str | None = None


@router.post("")
async def start_discover(
    body: DiscoverIn, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    run = DiscoveryRun(user_id=user.id, query=body.query, region=body.region, status="pending")
    db.add(run)
    await db.commit()
    await db.refresh(run)
    await queue.enqueue(DISCOVER_REQUESTS, {"run_id": str(run.id)})
    return {"run_id": str(run.id), "status": run.status}


@router.get("/{run_id}")
async def get_discover(
    run_id: UUID, db: AsyncSession = Depends(get_db), user=Depends(get_current_user)
):
    # ownership check: 404 (not 403) so other users' run ids are not enumerable
    run = (
        (
            await db.execute(
                select(DiscoveryRun).where(
                    DiscoveryRun.id == run_id, DiscoveryRun.user_id == user.id
                )
            )
        )
        .scalars()
        .first()
    )
    if not run:
        raise HTTPException(404, "not found")
    return {
        "run_id": str(run.id),
        "status": run.status,
        "query": run.query,
        "region": run.region,
        # sources_found stays the total (new + existing) for backward compatibility
        "sources_found": run.sources_found,
        "sources_new": run.sources_new,
        "sources_existing": run.sources_existing,
        "suppliers_found": run.suppliers_found,
        "stats": run.stats or {},
    }
