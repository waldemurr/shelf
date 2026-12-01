from __future__ import annotations
from arq.connections import RedisSettings
from app.core.config import settings
from backend.app.workers.tasks import (
    job_crawl, job_crawl_result, job_enrich, job_discover, job_index, job_dlq,
)

class WorkerSettings:
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    functions = [job_crawl, job_crawl_result, job_enrich, job_discover, job_index, job_dlq]
    max_jobs = settings.CRAWL_MAX_CONCURRENCY
    job_timeout = 120
    keep_result = 3600
