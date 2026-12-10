from __future__ import annotations

from uuid import UUID

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import DiscoveryRequest, DiscoveryRun, User
from app.db.session import get_db
from app.queue.redis_arq import queue
from app.queue.topics import DISCOVER_REQUESTS

router = APIRouter(prefix="/discover", tags=["discover"])

_REQUEST_COOLDOWN_KEY = "discovery_req:{user_id}"


class DiscoverIn(BaseModel):
    query: str
    region: str | None = None


@router.post("")
async def start_discover(
    body: DiscoverIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
):
    # R17: buyers do not start discovery directly — they queue a request for
    # manager/admin approval (POST /discover/requests or the agent).
    if user.role == "buyer":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "buyers submit discovery requests for approval; use POST /discover/requests",
        )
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


# ---- R17: buyer discovery requests ---------------------------------------------


class DiscoveryRequestIn(BaseModel):
    query: str
    region: str | None = None
    rationale: str | None = None


class DiscoveryRequestOut(BaseModel):
    id: str
    query: str
    region: str | None
    status: str
    review_note: str | None = None
    run_id: str | None = None
    created_at: str | None = None


def _req_out(r: DiscoveryRequest) -> dict:
    return {
        "id": str(r.id),
        "query": r.query,
        "region": r.region,
        "status": r.status,
        "review_note": r.review_note,
        "run_id": str(r.run_id) if r.run_id else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


async def _request_cooldown_left(user_id) -> int:
    try:
        redis = await queue.redis_client()
        ttl = await redis.ttl(_REQUEST_COOLDOWN_KEY.format(user_id=user_id))
        return max(ttl, 0)
    except Exception:
        return 0  # Redis down never blocks a request


@router.post("/requests", status_code=status.HTTP_202_ACCEPTED)
async def create_discovery_request(
    body: DiscoveryRequestIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """R17: buyer/manager queues a discovery request; a manager/admin reviews
    it in the admin panel. Rate-limited per user (cooldown, default 1h)."""
    if not body.query.strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "empty query")
    remaining = await _request_cooldown_left(user.id)
    if remaining > 0:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {
                "message": f"Запрос уже отправлен недавно. Повторите через {remaining}с.",
                "retry_after_seconds": remaining,
            },
        )
    req = DiscoveryRequest(
        user_id=user.id, query=body.query.strip(), region=body.region, rationale=body.rationale
    )
    db.add(req)
    await db.commit()
    try:
        redis = await queue.redis_client()
        await redis.set(
            _REQUEST_COOLDOWN_KEY.format(user_id=user.id),
            "1",
            ex=settings.DISCOVERY_REQUEST_COOLDOWN_SECONDS,
        )
    except Exception:
        pass
    return {"request_id": str(req.id), "status": req.status}


@router.get("/requests/mine")
async def my_discovery_requests(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    rows = (
        await db.execute(
            select(DiscoveryRequest)
            .where(DiscoveryRequest.user_id == user.id)
            .order_by(DiscoveryRequest.created_at.desc())
            .limit(50)
        )
    ).scalars().all()
    return {"items": [_req_out(r) for r in rows]}
