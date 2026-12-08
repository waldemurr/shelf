"""R6B subagent crawler: an LLM planner works a supplier domain iteratively.

Instead of R6A's fixed heuristic pipeline (score URLs once, fetch, extract),
a small planner loop reasons over what it has seen and picks the next pages:

1. candidate pool = sitemap URLs + links from the entry page;
2. per iteration the planner sees URL slugs of unseen candidates plus one-line
   digests of fetched pages and returns a few picks with reasons;
3. picked pages are fetched (plain HTTP first; pages yielding too little text
   may be re-rendered through Camoufox, rate-limited);
4. picked pages go through the SAME batch extraction as R6A
   (crawl_plan.batch_extract_pages — per-page fallback, maxItems-capped
   grammars), so supplier cards, ranking and UI are unchanged;
5. budgets are hard: max iterations, page budget, wall clock — the subagent
   runs in its OWN arq job so a pathological site cannot stall enrichment.

Stats keys (merged into run stats like R6A's): subagent_iterations,
subagent_pages_fetched, subagent_browser_renders, subagent_planner_calls,
subagent_planner_fallbacks, plus the shared crawl_* counters so run-budget
accounting keeps working. Feature-flag: ENABLE_SUBAGENT_CRAWL (default off —
R6A remains the production path until the benchmark in
docs/tickets/r6b-subagent-crawler.md passes).
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from urllib.parse import urlsplit

from app.ai.client import LLMError, llm
from app.core.config import settings
from app.db.session import SessionLocal
from app.fetchers.http import HttpFetcher
from app.workers.crawl_plan import (
    _entry_links,
    _plan_candidate_ok,
    _score_url,
    batch_extract_pages,
    sitemap_urls,
)
from app.workers.pipeline import domain_of

logger = logging.getLogger(__name__)

_http = HttpFetcher(timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS)
_browser_sem: asyncio.Semaphore | None = None

PLAN_SYSTEM = """You are a web-crawl planner for a food-supplier database.
Given a supplier homepage digest, candidate URLs from the same domain (slugs
only) and digests of pages already fetched, pick the next pages most likely to
carry supplier-relevant data: contacts/branches, product catalog, prices,
about/company. Prefer DIVERSE page kinds over near-duplicates; never pick the
entry page or anything already fetched. Return STRICT JSON:
{"picks": [{"url": "https://...", "reason": "one short line"}]}"""


def _slug(url: str) -> str:
    """Human-readable path slug for planner prompts ('produktsiya sugar')."""
    path = urlsplit(url).path or "/"
    words = re.split(r"[-_/?.]+", path.lower())
    return " ".join(w for w in words if w)[:80]


async def _render_with_browser(url: str, stats: dict) -> str | None:
    """Camoufox render for JS-heavy pages; gated by ENABLE_CAMOUFOX (the
    fetcher itself fails loudly when the flag is off)."""
    if not settings.ENABLE_CAMOUFOX:
        return None
    from app.workers.tasks import _camoufox, page_text

    global _browser_sem
    if _browser_sem is None:
        _browser_sem = asyncio.Semaphore(settings.SUBAGENT_BROWSER_CONCURRENCY)
    async with _browser_sem:
        try:
            doc = await asyncio.wait_for(
                _camoufox.fetch(url), timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS * 2
            )
        except Exception as e:
            logger.info("subagent: browser render failed url=%s err=%s", url, e)
            return None
    if doc.status == 200:
        stats["subagent_browser_renders"] = stats.get("subagent_browser_renders", 0) + 1
        return page_text(doc.html)
    return None


async def _fetch_pages(urls: list[str], *, stats: dict) -> list[tuple[str, str]]:
    """Fetch picked pages (HTTP first, optional browser fallback), returning
    (url, cleaned_text) for usable pages."""
    from app.workers.tasks import page_text

    sem = asyncio.Semaphore(settings.CRAWL_DOMAIN_CONCURRENCY)

    async def one(url: str) -> tuple[str, str] | None:
        async with sem:
            try:
                doc = await asyncio.wait_for(
                    _http.fetch(url), timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS
                )
            except Exception as e:
                logger.info("subagent: fetch failed url=%s err=%s", url, e)
                return None
            text = page_text(doc.html) if doc.status == 200 else ""
            if doc.status == 200 and len(text) >= settings.SUBAGENT_BROWSER_MIN_CHARS:
                return url, text
            # JS-heavy page: give the browser one shot before giving up
            rendered = await _render_with_browser(url, stats)
            if rendered and len(rendered) >= settings.SUBAGENT_BROWSER_MIN_CHARS:
                return url, rendered
            return None

    results = await asyncio.gather(*(one(u) for u in urls))
    pages = [r for r in results if r is not None]
    stats["subagent_pages_fetched"] = stats.get("subagent_pages_fetched", 0) + len(pages)
    # the shared R6A counter keeps run-budget accounting working
    stats["crawl_pages_fetched"] = stats.get("crawl_pages_fetched", 0) + len(pages)
    return pages


async def plan_next_pages(
    entry_url: str,
    entry_digest: str,
    candidates: list[str],
    visited_digests: dict[str, str],
    *,
    client=None,
    stats: dict | None = None,
) -> list[str]:
    """One planner call: pick up to SUBAGENT_PLAN_BATCH unseen URLs to fetch.

    Graceful degradation: if the LLM fails or returns garbage, fall back to
    the R6A heuristic scores so the loop always makes progress."""
    if not candidates:
        return []
    seen_lines = [
        f"- {u}: {d}" for u, d in list(visited_digests.items())[-12:]  # cap prompt size
    ] or ["- (none yet)"]
    cand_lines = [f"- {u} [{_slug(u)}]" for u in candidates[:40]]
    user_prompt = (
        f"ENTRY: {entry_url}\nDIGEST: {entry_digest}\n\n"
        "ALREADY FETCHED (never repeat):\n"
        + "\n".join(seen_lines)
        + "\n\nCANDIDATES (same domain):\n"
        + "\n".join(cand_lines)
        + f"\n\nPick up to {settings.SUBAGENT_PLAN_BATCH} candidates worth fetching next."
    )
    picks: list[str] = []
    try:
        result = await (client or llm).chat_json(
            "extraction", PLAN_SYSTEM, user_prompt, max_tokens=400
        )
        if stats is not None:
            stats["subagent_planner_calls"] = stats.get("subagent_planner_calls", 0) + 1
        raw_picks = result.data.get("picks") if result.ok and result.data else None
        for p in raw_picks or []:
            if isinstance(p, dict) and isinstance(p.get("url"), str):
                picks.append(p["url"])
    except LLMError as e:
        logger.info("subagent: planner call failed (%s); heuristic fallback", e)
    allowed = set(candidates)
    picks = [u for u in dict.fromkeys(picks) if u in allowed][: settings.SUBAGENT_PLAN_BATCH]
    if picks:
        return picks
    if stats is not None:
        stats["subagent_planner_fallbacks"] = stats.get("subagent_planner_fallbacks", 0) + 1
    return sorted(candidates, key=_score_url)[: settings.SUBAGENT_PLAN_BATCH]


def _digest(text: str, extraction: dict | None) -> str:
    """One line for the planner's ALREADY-FETCHED list."""
    head = " ".join(str(text)[:140].split())
    if extraction:
        name = extraction.get("name") or ""
        cats = ",".join((extraction.get("categories") or [])[:6])
        return f"{name} [{cats}] {head}".strip()[:160]
    return head


async def run_subagent_crawl(
    entry_url: str,
    entry_html: str,
    *,
    run_id: str | None = None,
    hints: list[str] | None = None,
    client=None,
) -> dict:
    """Full planner-driven crawl for one domain. Same contract as
    run_crawl_plan: extractions upsert through the pipeline, returns the stats
    delta (already merged into the run when run_id is given). `client` lets
    user-owned runs spend the user's BYO key (R4)."""
    from app.workers.tasks import page_text

    stats: dict = {}
    started = time.monotonic()
    entry_domain = domain_of(entry_url)
    entry_text = page_text(entry_html)

    candidates = await sitemap_urls(entry_url)
    candidates += _entry_links(entry_url, entry_html)
    pool: list[str] = []
    seen_urls: set[str] = set()
    for u in sorted(candidates, key=_score_url):
        if u == entry_url or u in seen_urls or not _plan_candidate_ok(u, entry_domain):
            continue
        seen_urls.add(u)
        pool.append(u)

    visited_digests: dict[str, str] = {}
    extractions: dict[str, dict] = {}
    iterations = 0
    while (
        iterations < settings.SUBAGENT_MAX_ITERATIONS
        and len(visited_digests) < settings.SUBAGENT_PAGE_BUDGET
        and pool
        and time.monotonic() - started < settings.SUBAGENT_WALL_CLOCK_SECONDS
    ):
        iterations += 1
        picks = await plan_next_pages(
            entry_url, entry_text[:300], pool[:40], visited_digests,
            client=client, stats=stats,
        )
        if not picks:
            break
        picked = set(picks)
        pool = [u for u in pool if u not in picked]
        # per-page budget granularity: never fetch past SUBAGENT_PAGE_BUDGET
        remaining = settings.SUBAGENT_PAGE_BUDGET - len(visited_digests)
        pages = await _fetch_pages(picks[: max(remaining, 0)], stats=stats)
        if not pages:
            continue
        texts: dict[str, str] = {url: text for url, text in pages}
        for url, text in pages:
            visited_digests[url] = _digest(text, None)
        for rec in await batch_extract_pages(pages, client=client, hints=hints, stats=stats):
            url = rec.get("source_url") or ""
            extractions[url] = rec
            visited_digests[url] = _digest(texts.get(url, ""), rec)
        if len(visited_digests) >= settings.SUBAGENT_PAGE_BUDGET:
            stats["subagent_budget_exhausted"] = 1
    stats["subagent_iterations"] = iterations

    n = 0
    if extractions:
        from app.workers.pipeline import upsert_supplier_from_extraction

        async with SessionLocal() as db:
            for url, rec in extractions.items():
                try:
                    await upsert_supplier_from_extraction(
                        db, rec, source_url=url, meta={"subagent": True, "crawl_plan": True}
                    )
                    n += 1
                except Exception as e:
                    logger.warning("subagent[%s]: upsert failed url=%s err=%s", run_id, url, e)
            await db.commit()
    logger.info(
        "subagent[%s]: stage=done domain=%s iterations=%d fetched=%d renders=%d "
        "planner_calls=%d planner_fallbacks=%d extractions=%d",
        run_id,
        entry_domain,
        iterations,
        stats.get("subagent_pages_fetched", 0),
        stats.get("subagent_browser_renders", 0),
        stats.get("subagent_planner_calls", 0),
        stats.get("subagent_planner_fallbacks", 0),
        n,
    )
    return stats
