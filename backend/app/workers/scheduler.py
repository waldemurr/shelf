from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.config import settings
from app.db.models import Source
from app.db.session import SessionLocal
from app.queue.redis_arq import queue
from app.queue.topics import CRAWL_REQUESTS
from app.workers.run_context import reap_stale_runs

logger = logging.getLogger(__name__)


async def tick():
    # R15: keep the admin's runtime knobs live in this process as well
    try:
        from app.core.runtime import refresh_runtime_settings

        await refresh_runtime_settings()
    except Exception:
        logger.exception("runtime settings refresh failed")

    # R18 / Q-018: runs whose worker died mid-job are failed by the reaper so
    # the UI never shows an eternally "running" run. Cheap: one indexed scan.
    try:
        await reap_stale_runs()
    except Exception:
        logger.exception("reaper failed")

    async with SessionLocal() as db:
        sources = (await db.execute(select(Source).where(Source.enabled.is_(True)))).scalars().all()
        for s in sources:
            due = s.last_run is None or (datetime.now(UTC) - s.last_run) > timedelta(
                seconds=s.crawl_interval
            )
            if not due:
                continue
            lag = await queue.lag(CRAWL_REQUESTS)
            if lag > settings.QUEUE_LAG_PAUSE_THRESHOLD:
                logger.warning("scheduler: backpressure, lag=%s", lag)
                return
            await queue.enqueue(
                CRAWL_REQUESTS, {"url": s.base_url, "source_id": str(s.id), "camoufox": False}
            )
            s.last_run = datetime.now(UTC)
        await db.commit()


async def main():
    while True:
        try:
            await tick()
        except Exception:
            logger.exception("scheduler tick failed")
        await asyncio.sleep(60)


if __name__ == "__main__":
    asyncio.run(main())
