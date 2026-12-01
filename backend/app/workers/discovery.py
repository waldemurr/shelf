from __future__ import annotations
import logging
from datetime import datetime, timezone
from sqlalchemy import select
from app.db.session import SessionLocal
from app.db.models import DiscoveryRun, Source
from backend.app.fetchers.http import HttpFetcher
from app.core.config import settings
from backend.app.ai import openrouter
from backend.app.ai.prompts import CLASSIFY_SYSTEM
from backend.app.workers.pipeline import register_discovered_source
from app.queue.redis_arq import queue
from app.queue.topics import CRAWL_REQUESTS

logger = logging.getLogger(__name__)
_http = HttpFetcher()

async def _candidate_urls(query: str, region: str | None) -> list[str]:
    # DuckDuckGo HTML endpoint as the free default provider.
    q = f"{query} поставщик {region or ''} site:.ru OR site:.by OR site:.kz".strip()
    url = "https://html.duckduckgo.com/html/"
    doc = await _http._client.post(url, data={"q": q})  # type: ignore[attr-defined]
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(doc.text, "lxml")
    urls: list[str] = []
    for a in soup.select("a.result__a"):
        href = a.get("href") or ""
        if href.startswith("http"):
            urls.append(href)
        if len(urls) >= settings.DISCOVER_MAX_URLS_PER_RUN:
            break
    return urls

async def run_discovery(run_id: str):
    async with SessionLocal() as db:
        run = await db.get(DiscoveryRun, run_id)
        if not run:
            return
        run.status = "running"
        await db.commit()

        found_urls: list[str] = []
        try:
            found_urls = await _candidate_urls(run.query, run.region)
        except Exception as e:
            logger.exception("discovery: candidate fetch failed: %s", e)

        sources_found = 0
        for u in found_urls:
            # classify with LLM (cheap tier)
            try:
                page = await _http.fetch(u)
                verdict = await openrouter.chat_json(
                    settings.OPENROUTER_MODEL_CLASSIFY, CLASSIFY_SYSTEM,
                    f"URL: {u}\n\nPAGE:\n{page.html[:4000]}",
                )
                if not verdict.get("is_supplier_page"):
                    continue
                src = await register_discovered_source(db, base_url=u, discovered_from=run.query)
                if src:
                    sources_found += 1
                    await queue.enqueue(CRAWL_REQUESTS, {"url": u, "source_id": str(src.id)})
            except Exception:
                logger.exception("discovery: url failed %s", u)

        run.sources_found = sources_found
        run.status = "done"
        run.finished_at = datetime.now(timezone.utc)
        await db.commit()
