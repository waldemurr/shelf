"""R6A crawl plan: polite, budgeted multi-page crawling per supplier domain.

Discovery registers a domain from one URL; the plan then works the WHOLE domain
politely instead of judging it by its homepage alone:

1. sitemap discovery — robots.txt `Sitemap:` lines, sitemap.xml, one level of
   sitemap index recursion;
2. pagination — pagination links the site itself publishes on the entry page
   (`?page=N`, `/page/N/`, Bitrix `PAGEN_1=N`) extended by a small look-ahead;
3. prioritisation — contact/catalog/product/branch pages first, assets never;
4. per-domain politeness — at most CRAWL_DOMAIN_CONCURRENCY pages in flight,
   0..CRAWL_DOMAIN_JITTER_MS random pause per fetch, CRAWL_PAGE_TIMEOUT_SECONDS
   per page;
5. budgets — CRAWL_MAX_PAGES_PER_DOMAIN pages per domain and CRAWL_PAGE_BUDGET
   pages per run (counter lives in run.stats.crawl_pages_fetched; concurrent
   domains may slightly overshoot the run budget — it is a politeness knob,
   not a correctness one);
6. batch extraction — up to EXTRACTION_BATCH_SIZE cleaned page texts per LLM
   call returning an array; when a batch call fails, every page of that batch
   falls back to single-page extraction.

Run stats keys: crawl_pages_fetched, crawl_batches, crawl_batch_fallbacks,
crawl_extractions.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from urllib.parse import urljoin, urlsplit

from app.ai.client import LLMError, llm
from app.ai.prompts import BATCH_EXTRACT_JSON_SCHEMA, EXTRACT_SCHEMA, EXTRACT_SYSTEM
from app.core.config import settings
from app.db.session import SessionLocal
from app.fetchers.http import HttpFetcher
from app.workers.pipeline import domain_of
from app.workers.run_context import maybe_checkpoint
from app.workers.tasks import _extract, page_text

logger = logging.getLogger(__name__)

_http = HttpFetcher(timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS)

# Same suffix / host blocklist semantics as discovery.is_junk_url, applied to
# plan candidates so assets and junk never consume page budget.
_JUNK_SUFFIXES = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx", ".jpg", ".png", ".xml")

# Pages that carry supplier-relevant data, in priority order (lower = better).
_PRIORITY = (
    r"kontakt|contact|контакт",
    r"filial|филиал|branch|офис|offic",
    r"katalog|catalog|produk|product|продукц|тов",
    r"cena|цена|price|прайс|opt|опт",
    r"o-kompanii|about|о-компани",
    r"dostavka|delivery|доставк",
)

BATCH_EXTRACT_INSTRUCTION = """

You will receive SEVERAL pages from the SAME supplier website, separated by
"===PAGE i (url) ===" headers. Extract data for EACH page independently and
return STRICT JSON: {"pages": [<page 1 object>, <page 2 object>, ...]} — one
object per input page, in the SAME ORDER, each object matching the schema
below. Add the key "url" to each object, copied EXACTLY from that page's
header. Objects may be mostly null: a contacts page contributes contacts and
locations, a catalog page contributes categories — that is expected."""


def _score_url(url: str) -> int:
    """Lower is better; 50 = no signal."""
    low = url.lower()
    for i, pat in enumerate(_PRIORITY):
        if re.search(pat, low):
            return i
    return 50


def _plan_candidate_ok(url: str, entry_domain: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in {"http", "https"}:
        return False
    if domain_of(url) != entry_domain:
        return False
    if url.lower().split("?", 1)[0].endswith(_JUNK_SUFFIXES):
        return False
    return True


# ---- 1: sitemap discovery ----------------------------------------------------------


def _parse_locs(xml_text: str) -> list[str]:
    """Namespace-agnostic <loc> extraction from a sitemap document."""
    import re as _re

    return [m.strip() for m in _re.findall(r"<loc>\s*(.*?)\s*</loc>", xml_text, re.S)]


async def sitemap_urls(base_url: str, *, max_child_sitemaps: int = 5) -> list[str]:
    """URLs from robots.txt-declared sitemaps and /sitemap.xml, one index level deep."""
    parts = urlsplit(base_url)
    root = f"{parts.scheme or 'https'}://{parts.netloc}"
    tried: list[str] = []

    from app.workers.discovery import _UA

    async def _get(url: str) -> str:
        try:
            resp = await asyncio.wait_for(
                _http._client.get(url, headers={"User-Agent": _UA}),
                timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS,
            )
            return resp.text if resp.status_code == 200 else ""
        except Exception:
            return ""

    robots = await _get(f"{root}/robots.txt")
    sitemap_urls_found: list[str] = []
    for line in robots.splitlines():
        if line.lower().startswith("sitemap:"):
            sitemap_urls_found.append(line.split(":", 1)[1].strip())
    if not sitemap_urls_found:
        sitemap_urls_found = [f"{root}/sitemap.xml"]
    tried.extend(sitemap_urls_found[:2])

    out: list[str] = []
    for sm in tried:
        xml = await _get(sm)
        if not xml:
            continue
        locs = _parse_locs(xml)
        # sitemap index: children are themselves .xml files — one more hop
        children = [u for u in locs if u.lower().split("?", 1)[0].endswith(".xml")]
        pages = [u for u in locs if not u.lower().split("?", 1)[0].endswith(".xml")]
        out.extend(pages)
        for child in children[:max_child_sitemaps]:
            cxml = await _get(child)
            if cxml:
                out.extend(_parse_locs(cxml))
    return out


# ---- 2: pagination -----------------------------------------------------------------

_PAGE_PAT = re.compile(r"[?&](page|PAGEN_\d+|pagen)=(\d+)", re.I)


async def pagination_urls(entry_url: str, entry_html: str, *, lookahead: int = 3) -> list[str]:
    """Pagination URLs the site itself publishes, extended by a small look-ahead.

    Blindly probing page N+1 patterns costs budget on sites without pagination,
    so only sequences already visible on the entry page are extended.
    """
    from bs4 import BeautifulSoup

    try:
        soup = BeautifulSoup(entry_html, "lxml")
    except Exception:
        return []
    found: dict[str, tuple[str, int]] = {}  # stripped base -> (page param name, max page seen)
    for a in soup.find_all("a", href=True):
        href = urljoin(entry_url, a["href"])
        m = _PAGE_PAT.search(href)
        if not m:
            continue
        base = _PAGE_PAT.sub("", href).rstrip("?&")
        n = int(m.group(2))
        prev = found.get(base)
        if prev is None or n > prev[1]:
            found[base] = (m.group(1), n)
    out: list[str] = []
    for base, (param, max_n) in found.items():
        # keep the already-linked pages (cheap: they are real) plus look-ahead
        for n in list(range(2, max_n + 1)) + [max_n + i for i in range(1, lookahead + 1)]:
            sep = "&" if "?" in base else "?"
            out.append(f"{base}{sep}{param}={n}")
    # dedupe, preserve order
    return list(dict.fromkeys(out))


# ---- 3+4: politeness-bounded fetch ---------------------------------------------------


async def fetch_pages(urls: list[str], *, stats: dict | None = None) -> list[tuple[str, str]]:
    """Fetch candidate pages concurrently within the per-domain budget and
    politeness knobs; returns [(url, html)] for usable 200-HTML pages.

    R18: every page start is a cancellation checkpoint (no-op without a run
    context, e.g. tests)."""
    await maybe_checkpoint("collect")
    urls = urls[: settings.CRAWL_MAX_PAGES_PER_DOMAIN]
    sem = asyncio.Semaphore(settings.CRAWL_DOMAIN_CONCURRENCY)

    async def one(url: str) -> tuple[str, str] | None:
        async with sem:
            # R18: the token is observed BETWEEN CRAWL PAGES — an in-flight
            # fetch finishes, the next page never starts.
            await maybe_checkpoint("collect")
            if settings.CRAWL_DOMAIN_JITTER_MS:
                # politeness jitter, not crypto
                await asyncio.sleep(random.uniform(  # noqa: S311
                    0, settings.CRAWL_DOMAIN_JITTER_MS / 1000.0
                ))
            try:
                doc = await asyncio.wait_for(
                    _http.fetch(url), timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS
                )
            except Exception as e:
                logger.info("crawl-plan: fetch failed url=%s err=%s", url, e)
                return None
            if doc.status == 200 and len(doc.html) >= 1000:
                return url, doc.html
            return None

    results = await asyncio.gather(*(one(u) for u in urls))
    pages = [r for r in results if r is not None]
    if stats is not None:
        stats["crawl_pages_fetched"] = stats.get("crawl_pages_fetched", 0) + len(pages)
    return pages


# ---- 6: batch extraction with per-page fallback ---------------------------------------


async def batch_extract_pages(
    pages: list[tuple[str, str]],
    *,
    client=None,
    hints: list[str] | None = None,
    stats: dict | None = None,
) -> list[dict]:
    """Extract per-page records in batches of EXTRACTION_BATCH_SIZE; per-page
    fallback when a batch call fails. Returns usable extraction dicts with
    source_url attached (category hints unioned in, like job_enrich)."""
    if not pages:
        return []
    texts = [(u, page_text(h)) for u, h in pages]
    size = max(1, settings.EXTRACTION_BATCH_SIZE)
    out: list[dict] = []
    for i in range(0, len(texts), size):
        chunk = texts[i : i + size]
        data = await _extract_batch_chunk(chunk, client=client)
        if stats is not None:
            stats["crawl_batches"] = stats.get("crawl_batches", 0) + 1
        got: dict[str, dict] = {}
        if data and isinstance(data.get("pages"), list):
            by_url = {
                p.get("url"): p
                for p in data["pages"]
                if isinstance(p, dict) and isinstance(p.get("url"), str)
            }
            for url, _text in chunk:
                rec = by_url.get(url)
                if rec is None and len(by_url) == 1:
                    rec = next(iter(by_url.values()))  # model echoed one url for all
                if rec is not None:
                    got[url] = rec
        if len(got) < len(chunk):
            # per-page fallback for the pages the batch did not answer for
            for url, text in chunk:
                if url in got:
                    continue
                rec = await _extract(url, text, client=client)
                if rec is not None:
                    got[url] = rec
                if stats is not None:
                    stats["crawl_batch_fallbacks"] = stats.get("crawl_batch_fallbacks", 0) + 1
        for url, rec in got.items():
            if not rec.get("is_supplier_page", True):
                continue
            known = {c.lower() for c in (rec.get("categories") or []) if isinstance(c, str)}
            rec["categories"] = list(rec.get("categories") or []) + [
                h for h in (hints or []) if h.lower() not in known
            ]
            rec["source_url"] = url
            out.append(rec)
            if stats is not None:
                stats["crawl_extractions"] = stats.get("crawl_extractions", 0) + 1
    return out


async def _extract_batch_chunk(chunk: list[tuple[str, str]], *, client=None) -> dict | None:
    first_url = chunk[0][0]
    body = "\n\n".join(f"===PAGE {i + 1} ({u}) ===\n{text}" for i, (u, text) in enumerate(chunk))
    user_prompt = (
        f"URL: {first_url}\n\nExtract per schema:\n{EXTRACT_SCHEMA}\n\n"
        f"PAGES ({len(chunk)}):\n{body}\n"
        f"\nReturn one object per page as described.{BATCH_EXTRACT_INSTRUCTION}"
    )
    # R18: checkpoint before the batch-extraction LLM call
    await maybe_checkpoint("collect")
    try:
        # Real JSON schema (qwen4 matrix A2/A4: 100% strict parses with
        # grammar-constrained decoding + thinking off). maxItems caps bound
        # directory pages; 8000 covers 5 capped page objects (~2.2k each).
        result = await (client or llm).chat_json(
            "extraction", EXTRACT_SYSTEM, user_prompt, schema=BATCH_EXTRACT_JSON_SCHEMA,
            max_tokens=8000,
        )
    except LLMError as e:
        logger.warning("crawl-plan: batch extraction failed: %s", e)
        return None
    if not result.ok:
        logger.warning(
            "crawl-plan: batch extraction unusable mode=%s err=%s", result.mode, result.error
        )
        return None
    return result.data


# ---- orchestration ---------------------------------------------------------------------


async def run_crawl_plan(
    entry_url: str,
    entry_html: str,
    *,
    run_id: str | None = None,
    hints: list[str] | None = None,
    client=None,
) -> dict:
    """Full plan for one domain. Returns the stats delta (already merged into
    the run's stats when run_id is given). Deep-page extractions are upserted
    through the same pipeline the enrich job uses, so suppliers created from
    deep pages carry contacts-with-roles, locations and multi-category data.
    `client` lets user-owned runs extract on their own key (R4)."""
    stats: dict = {}
    entry_domain = domain_of(entry_url)
    await maybe_checkpoint("collect")  # R18: heartbeat + cancel on plan start

    # sitemap + pagination candidates, scored, same-domain only
    candidates = await sitemap_urls(entry_url)
    n_sitemap = len(candidates)
    candidates += await pagination_urls(entry_url, entry_html)
    # links on the entry page itself (contact/catalog anchors) as a third source
    candidates += _entry_links(entry_url, entry_html)
    seen_urls: set[str] = set()
    planned: list[str] = []
    for u in sorted(candidates, key=_score_url):
        if u == entry_url or u in seen_urls or not _plan_candidate_ok(u, entry_domain):
            continue
        seen_urls.add(u)
        planned.append(u)
    # run-level page budget (see module docstring for the race caveat)
    remaining = settings.CRAWL_PAGE_BUDGET
    if run_id:
        from app.db.models import DiscoveryRun

        async with SessionLocal() as db:
            run = await db.get(DiscoveryRun, run_id)
            used = int(((run.stats or {}).get("crawl_pages_fetched")) or 0) if run else 0
            remaining = max(0, settings.CRAWL_PAGE_BUDGET - used)
    planned = planned[: settings.CRAWL_MAX_PAGES_PER_DOMAIN][:remaining]
    if not planned:
        logger.info(
            "crawl-plan[%s]: no deep pages for %s (sitemap urls=%d)",
            run_id,
            entry_domain,
            n_sitemap,
        )
        return stats

    logger.info(
        "crawl-plan[%s]: stage=plan domain=%s sitemap_urls=%d planned=%d",
        run_id,
        entry_domain,
        n_sitemap,
        len(planned),
    )
    pages = await fetch_pages(planned, stats=stats)
    if not pages:
        return stats
    extractions = await batch_extract_pages(pages, client=client, hints=hints, stats=stats)
    n = 0
    if extractions:
        from app.workers.pipeline import upsert_supplier_from_extraction

        async with SessionLocal() as db:
            for rec in extractions:
                url = rec.pop("source_url", None) or entry_url
                try:
                    await upsert_supplier_from_extraction(
                        db, rec, source_url=url, meta={"crawl_plan": True}
                    )
                    n += 1
                except Exception as e:
                    logger.warning("crawl-plan[%s]: upsert failed url=%s err=%s", run_id, url, e)
            await db.commit()
    logger.info(
        "crawl-plan[%s]: stage=done domain=%s fetched=%d batches=%d fallbacks=%d extractions=%d",
        run_id,
        entry_domain,
        stats.get("crawl_pages_fetched", 0),
        stats.get("crawl_batches", 0),
        stats.get("crawl_batch_fallbacks", 0),
        n,
    )
    return stats


def _entry_links(entry_url: str, entry_html: str, limit: int = 30) -> list[str]:
    from bs4 import BeautifulSoup

    try:
        soup = BeautifulSoup(entry_html, "lxml")
    except Exception:
        return []
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        href = urljoin(entry_url, a["href"])
        if href.startswith(("mailto:", "tel:", "#", "javascript:")):
            continue
        out.append(href.split("#", 1)[0])
        if len(out) >= limit:
            break
    return out
