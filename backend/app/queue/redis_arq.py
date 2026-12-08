from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from arq import create_pool
from arq.connections import RedisSettings
from arq.constants import default_queue_name

from app.core.config import settings

# Map logical topic -> arq job function name (registered in WorkerSettings)
TOPIC_TO_JOB = {
    "crawl.requests": "job_crawl",
    "crawl.results": "job_crawl_result",
    "crawl.subagent": "job_subagent_crawl",
    "supplier.enrich": "job_enrich",
    "discover.requests": "job_discover",
    "supplier.upserts": "job_index",
    "dlq": "job_dlq",
}


class RedisArqQueue:
    def __init__(self) -> None:
        self._pool = None

    async def _get_pool(self):
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(settings.REDIS_URL))
        return self._pool

    async def redis_client(self):
        """Raw redis pool for non-queue uses (agent cache, rate limits)."""
        return await self._get_pool()

    async def enqueue(self, topic: str, payload: dict) -> str:
        pool = await self._get_pool()
        job_name = TOPIC_TO_JOB[topic]
        job = await pool.enqueue_job(job_name, payload)
        return job.job_id if job else ""

    async def consume(self, topic: str, handler: Callable[[dict], Awaitable[Any]]) -> None:
        # arq dispatches by job name; handlers are wired in WorkerSettings.
        raise NotImplementedError("Use arq WorkerSettings for consumption")

    async def pause(self, topic: str) -> None:
        pool = await self._get_pool()
        await pool.set(f"queue:paused:{topic}", "1")

    async def resume(self, topic: str) -> None:
        pool = await self._get_pool()
        await pool.delete(f"queue:paused:{topic}")

    async def lag(self, topic: str) -> int:
        pool = await self._get_pool()
        # arq enqueues all jobs into a single sorted set (arq.constants.default_queue_name);
        # it does not keep per-job queues, so lag is the whole queue's depth.
        return await pool.zcard(default_queue_name)


queue: RedisArqQueue = RedisArqQueue()
