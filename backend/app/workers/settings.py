from __future__ import annotations

import logging

from arq.connections import RedisSettings
from arq.cron import cron

from app.core.config import settings
from app.workers.tasks import (
    job_backup,
    job_crawl,
    job_crawl_result,
    job_discover,
    job_dlq,
    job_subagent_crawl,
    job_enrich,
    job_index,
)

# arq's CLI installs its own dictConfig that leaves non-arq loggers at WARNING;
# surface the app's INFO stage logs (LLM/discovery traces) explicitly.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    force=True,
)


class WorkerSettings:
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    functions = [
    job_crawl,
    job_crawl_result,
    job_subagent_crawl,
    job_enrich,
    job_discover,
    job_index,
    job_dlq,
]
    max_jobs = settings.CRAWL_MAX_CONCURRENCY
    # Multi-round discovery (search + classify per candidate + LLM seed sites) is
    # long-running; a 120s timeout silently cancels it mid-run.
    job_timeout = 1800
    keep_result = 3600
    # Daily pg_dump backup (UTC), scheduled inside the worker container.
    # BACKUP_ENABLED=false removes the schedule entirely; on-demand backups
    # stay available via app.scripts.backup.
    cron_jobs = (
        [
            cron(
                job_backup,
                name="job_backup",
                hour=settings.BACKUP_CRON_HOUR,
                minute=settings.BACKUP_CRON_MINUTE,
            )
        ]
        if settings.BACKUP_ENABLED
        else []
    )

    async def on_startup(self):
        # R11: taxonomy re-seed on boot (idempotent; refreshes synonyms from the
        # compose-mounted data/categories.csv so match_categories sees new rows).
        logger = logging.getLogger(__name__)
        try:
            from app.db.session import SessionLocal
            from app.scripts.seed import load_categories

            async with SessionLocal() as db:
                await load_categories(db)
            logger.info("taxonomy re-seeded on boot")
        except Exception as e:  # discovery must survive a missing CSV/db hiccup
            logger.warning("category re-seed skipped: %s", e)
