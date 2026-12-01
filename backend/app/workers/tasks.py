from __future__ import annotations
import logging
from sqlalchemy import select
from app.db.session import SessionLocal
from app.db.models import Source, CrawlJob, DiscoveryRun, Supplier
from backend.app.fetchers.http import HttpFetcher
from backend.app.fetchers.camoufox import CamoufoxFetcher
from app.core.config import settings
from backend.app.ai import openrouter
from backend.app.ai.prompts import EXTRACT_SYSTEM, EXTRACT_SCHEMA, CLASSIFY_SYSTEM, RATIONALE_SYSTEM
from backend.app.workers.pipeline import upsert_supplier_from_extraction, register_discovered_source

logger = logging.getLogger(__name__)

_http = HttpFetcher()
_camoufox = CamoufoxFetcher()

def _pick_fetcher(enable_camoufox: bool):
    return _camoufox if (enable_camoufox and settings.ENABLE_CAMOUFOX) else _http

async def job_crawl(ctx, payload: dict):
    url = payload["url"]
    enable_cf = payload.get("camoufox", False)
    fetcher = _pick_fetcher(enable_cf)
    doc = await fetcher.fetch(url)
    async with SessionLocal() as db:
        db.add(CrawlJob(source_id=payload.get("source_id"), status="done",
                        payload={"url": url, "status": doc.status}, attempts=1))
        await db.commit()
    # chain: hand off to extraction
    from app.queue.redis_arq import queue
    from app.queue.topics import SUPPLIER_ENRICH
    await queue.enqueue(SUPPLIER_ENRICH, {"url": url, "html": doc.html[:200_000]})

async def job_crawl_result(ctx, payload: dict):
    return {"ok": True}

async def job_enrich(ctx, payload: dict):
    url = payload["url"]
    html = payload["html"]
    user_prompt = f"URL: {url}\n\nExtract per schema:\n{EXTRACT_SCHEMA}\n\nPAGE TEXT:\n{html[:12000]}"
    data = await openrouter.chat_json(settings.OPENROUTER_MODEL_EXTRACT, EXTRACT_SYSTEM, user_prompt)
    if not data or not data.get("is_supplier_page", True):
        logger.info("enrich: not a supplier page", extra={"url": url})
        return {"ok": False}
    async with SessionLocal() as db:
        await upsert_supplier_from_extraction(db, data, source_url=url)
        await db.commit()
    return {"ok": True}

async def job_discover(ctx, payload: dict):
    from backend.app.workers.discovery import run_discovery
    await run_discovery(payload["run_id"])

async def job_index(ctx, payload: dict):
    return {"ok": True}

async def job_dlq(ctx, payload: dict):
    logger.error("dlq", extra={"payload": payload})
