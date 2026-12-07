from __future__ import annotations
import logging
from collections.abc import Callable
from datetime import datetime, timezone
from app.db.session import SessionLocal
from app.db.models import DiscoveryRun
from app.fetchers.http import HttpFetcher
from app.core.config import settings
from app.ai.client import llm, LLMError
from app.ai.prompts import CLASSIFY_SYSTEM
from app.workers.pipeline import register_discovered_source
from app.queue.redis_arq import queue
from app.queue.topics import CRAWL_REQUESTS

logger = logging.getLogger(__name__)
_http = HttpFetcher()

_DDGBLOCK_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)

def _extract_urls_ddg(html: str, limit: int) -> list[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    urls: list[str] = []
    for a in soup.select("a.result__a, a.result-link"):
        href = a.get("href") or ""
        # DDG lite wraps results in /l/?uddg=<urlencoded>
        if "duckduckgo.com/l/" in href and "uddg=" in href:
            from urllib.parse import urlparse, parse_qs
            qs = parse_qs(urlparse(href).query)
            href = (qs.get("uddg") or [""])[0]
        if href.startswith("http"):
            urls.append(href)
        if len(urls) >= limit:
            break
    return urls

def _unwrap_bing_redirect(href: str) -> str:
    """Bing wraps results in /ck/a?u=a1<base64(target)> — decode to the real URL."""
    if "bing.com/ck/" not in href:
        return href
    from urllib.parse import urlparse, parse_qs
    u = (parse_qs(urlparse(href).query).get("u") or [""])[0]
    if u.startswith("a1"):
        import base64
        try:
            pad = u[2:] + "=" * (-len(u[2:]) % 4)
            return base64.urlsafe_b64decode(pad).decode("utf-8", "replace")
        except Exception:
            return href
    return href

def _extract_urls_bing(html: str, limit: int) -> list[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    urls: list[str] = []
    for a in soup.select("li.b_algo h2 a[href], h2 a[href]"):
        href = _unwrap_bing_redirect(a.get("href") or "")
        if href.startswith("http") and "bing.com" not in href:
            urls.append(href)
        if len(urls) >= limit:
            break
    return urls

async def _candidate_urls(query: str, region: str | None) -> list[str]:
    # Free HTML search endpoints, tried in order: DDG (html, lite) then Bing.
    # Note: Bing ignores `site:` OR-syntax, so it gets a plain query.
    region_part = f" {region}" if region else ""
    ddg_q = f"{query} поставщик {region or ''} site:.ru OR site:.by OR site:.kz".strip()
    bing_q = f"{query} оптовый поставщик продуктов питание {region_part} купить оптом".strip()
    providers: list[tuple[str, str, dict, Callable[[str, int], list[str]]]] = [
        ("ddg-html", "https://html.duckduckgo.com/html/", {"data": {"q": ddg_q}}, _extract_urls_ddg),
        ("ddg-lite", "https://lite.duckduckgo.com/lite/", {"data": {"q": ddg_q}}, _extract_urls_ddg),
        ("bing-html", "https://www.bing.com/search",
         {"params": {"q": bing_q, "setlang": "ru"}}, _extract_urls_bing),
    ]
    urls: list[str] = []
    for name, endpoint, kw, extractor in providers:
        try:
            doc = await _http._client.post(  # type: ignore[attr-defined]
                endpoint, headers={"User-Agent": _DDGBLOCK_UA}, **kw,
            )
        except Exception as e:
            logger.warning("discovery: search fetch failed provider=%s err=%s", name, e)
            continue
        if doc.status_code != 200:
            logger.warning(
                "discovery: search anomaly provider=%s status=%d (bot challenge?)",
                name, doc.status_code,
            )
            continue
        urls = extractor(doc.text, settings.DISCOVER_MAX_URLS_PER_RUN)
        if urls:
            logger.info("discovery: search provider ok provider=%s urls=%d", name, len(urls))
            break
        logger.warning("discovery: search returned no anchors provider=%s", name)
    return urls

async def run_discovery(run_id: str):
    async with SessionLocal() as db:
        run = await db.get(DiscoveryRun, run_id)
        if not run:
            return
        model = settings.LLM_MODEL_CLASSIFIER or settings.LLM_MODEL
        logger.info(
            "discovery[%s]: stage=collect query=%r region=%r provider=%s model=%s",
            run_id, run.query, run.region, settings.LLM_BASE_URL, model,
        )
        run.status = "running"
        await db.commit()

        found_urls: list[str] = []
        try:
            found_urls = await _candidate_urls(run.query, run.region)
        except Exception as e:
            logger.exception("discovery[%s]: stage=collect failed: %s", run_id, e)
        logger.info("discovery[%s]: stage=collect done urls=%d", run_id, len(found_urls))

        sources_found = 0
        rejected = 0
        rejected_reasons: list[str] = []
        for u in found_urls:
            try:
                page = await _http.fetch(u)
            except Exception as e:
                logger.info("discovery[%s]: stage=fetch failed url=%s err=%s", run_id, u, e)
                rejected += 1
                rejected_reasons.append(f"fetch failed: {u}")
                continue
            try:
                result = await llm.chat_json(
                    "classifier", CLASSIFY_SYSTEM,
                    f"URL: {u}\n\nPAGE:\n{page.html[:4000]}",
                    max_tokens=256,
                )
            except LLMError as e:
                logger.error("discovery[%s]: stage=classify failed url=%s err=%s", run_id, u, e)
                rejected += 1
                rejected_reasons.append(f"classifier error: {e}")
                continue
            if not result.ok:
                logger.error(
                    "discovery[%s]: stage=classify unparseable url=%s mode=%s err=%s",
                    run_id, u, result.mode, result.error,
                )
                rejected += 1
                rejected_reasons.append(f"unparseable LLM output: {u}")
                continue
            verdict = result.data
            if not verdict.get("is_supplier_page"):
                reason = verdict.get("reason") or "no reason given"
                logger.info(
                    "discovery[%s]: stage=classify rejected url=%s confidence=%s reason=%s",
                    run_id, u, verdict.get("confidence"), reason,
                )
                rejected += 1
                rejected_reasons.append(f"{u}: {reason}")
                continue
            src = await register_discovered_source(db, base_url=u, discovered_from=run.query)
            if src:
                sources_found += 1
                logger.info("discovery[%s]: stage=register accepted url=%s source_id=%s",
                            run_id, u, src.id)
                await queue.enqueue(CRAWL_REQUESTS, {"url": u, "source_id": str(src.id)})
                logger.info("discovery[%s]: stage=enqueue crawl url=%s", run_id, u)
            else:
                logger.info("discovery[%s]: stage=register duplicate url=%s", run_id, u)

        if sources_found == 0:
            logger.warning(
                "discovery[%s]: stage=summary sources_found=0 urls=%d rejected=%d reasons=%s",
                run_id, len(found_urls), rejected, "; ".join(rejected_reasons[:10]) or "none",
            )
        else:
            logger.info(
                "discovery[%s]: stage=summary sources_found=%d urls=%d rejected=%d",
                run_id, sources_found, len(found_urls), rejected,
            )

        run.sources_found = sources_found
        run.status = "done"
        run.finished_at = datetime.now(timezone.utc)
        await db.commit()
