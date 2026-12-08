from __future__ import annotations

import statistics
from datetime import datetime

from fastapi import APIRouter, Depends, Query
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


@router.get("/discovery/stats")
async def discovery_stats(
    since: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Aggregate per-run discovery stats: trends without hand-written SQL."""
    q = select(DiscoveryRun).where(DiscoveryRun.status == "done")
    if since is not None:
        q = q.where(DiscoveryRun.started_at >= since)
    runs = (await db.execute(q.order_by(DiscoveryRun.started_at.desc()).limit(200))).scalars().all()

    def series(key: str) -> list[float]:
        vals = []
        for r in runs:
            v = (r.stats or {}).get(key)
            if isinstance(v, (int, float)):
                vals.append(float(v))
        return vals

    def agg(vals: list[float]) -> dict | None:
        if not vals:
            return None
        return {
            "n": len(vals),
            "mean": round(statistics.fmean(vals), 2),
            "median": round(statistics.median(vals), 2),
        }

    llm_tokens = [
        float((r.stats or {}).get("llm", {}).get("tokens_in", 0))
        + float((r.stats or {}).get("llm", {}).get("tokens_out", 0))
        for r in runs
    ]
    return {
        "runs": len(runs),
        "sources_new": agg([float(r.sources_new) for r in runs]),
        "sources_existing": agg([float(r.sources_existing) for r in runs]),
        "rounds": agg(series("rounds")),
        "duration_ms": agg(series("duration_ms")),
        "urls_fetched": agg(series("urls_fetched")),
        "camoufox_fallbacks": agg(series("camoufox_fallbacks")),
        "junk_prefiltered": agg(series("junk_prefiltered")),
        "llm_tokens": agg(llm_tokens),
    }
