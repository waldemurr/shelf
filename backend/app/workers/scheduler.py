from __future__ import annotations
import asyncio
import logging
from datetime import datetime, timezone, timedelta
from sqlalchemy import select
from app.db.session import SessionLocal
from app.db.models import Source
from app.queue.redis_arq import queue
from app.queue.topics import CRAWL_REQUESTS, CRAWL_RESULTS
from app.core.config import settings

logger = logging.getLogger(__name__)

async def tick():
    async with SessionLocal() as db:
        sources = (await db.execute(select(Source).where(Source.enabled.is_(True)))).scalars().all()
        for s in sources:
            due = s.last_run is None or (datetime.now(timezone.utc) - s.last_run) > timedelta(seconds=s.crawl_interval)
            if not due:
                continue
            lag = await queue.lag(CRAWL_REQUESTS)
            if lag > settings.QUEUE_LAG_PAUSE_THRESHOLD:
                logger.warning("scheduler: backpressure, lag=%s", lag)
                return
            await queue.enqueue(CRAWL_REQUESTS, {"url": s.base_url, "source_id": str(s.id),
                                                  "camoufox": False})
            s.last_run = datetime.now(timezone.utc)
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
