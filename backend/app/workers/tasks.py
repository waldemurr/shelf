from __future__ import annotations
import logging
from sqlalchemy import select
from app.db.session import SessionLocal
from app.db.models import Source, CrawlJob, DiscoveryRun, Supplier
from app.fetchers.http import HttpFetcher
from app.fetchers.camoufox import CamoufoxFetcher
from app.core.config import settings
from app.ai.client import llm
from app.ai.prompts import EXTRACT_SYSTEM, EXTRACT_SCHEMA
from app.workers.pipeline import upsert_supplier_from_extraction, register_discovered_source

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
    model = settings.LLM_MODEL_EXTRACTION or settings.LLM_MODEL
    logger.info("enrich: stage=extract url=%s provider=%s model=%s html_chars=%d",
                url, settings.LLM_BASE_URL, model, len(html))
    user_prompt = f"URL: {url}\n\nExtract per schema:\n{EXTRACT_SCHEMA}\n\nPAGE TEXT:\n{html[:12000]}"
    result = await llm.chat_json("extraction", EXTRACT_SYSTEM, user_prompt, schema=EXTRACT_SCHEMA)
    if not result.ok:
        logger.error("enrich: extraction unusable url=%s mode=%s err=%s", url, result.mode, result.error)
        return {"ok": False}
    data = result.data
    if not data.get("is_supplier_page", True):
        logger.info("enrich: not a supplier page url=%s confidence=%s",
                    url, data.get("confidence"))
        return {"ok": False}
    async with SessionLocal() as db:
        await upsert_supplier_from_extraction(db, data, source_url=url)
        await db.commit()
    logger.info("enrich: upserted supplier name=%r url=%s fields=%d",
                data.get("name"), url, sum(1 for v in data.values() if v))
    return {"ok": True}

async def job_discover(ctx, payload: dict):
    from app.workers.discovery import run_discovery
    await run_discovery(payload["run_id"])

async def job_index(ctx, payload: dict):
    return {"ok": True}

async def job_dlq(ctx, payload: dict):
    logger.error("dlq", extra={"payload": payload})
