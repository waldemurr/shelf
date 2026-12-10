from __future__ import annotations

import logging
import re
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from app.ai.client import LLMError, llm, start_usage_tracking, stop_usage_tracking
from app.ai.prompts import CLASSIFY_SYSTEM
from app.ai.resolver import BYOBudgetExceeded, resolve_client
from app.core.config import settings
from app.core.geo import expand_city_region
from app.db.models import DiscoveryRun
from app.db.session import SessionLocal
from app.fetchers.camoufox import CamoufoxFetcher
from app.fetchers.http import HttpFetcher
from app.queue.redis_arq import queue
from app.queue.topics import CRAWL_REQUESTS
from app.workers.pipeline import register_discovered_source
from app.workers.run_context import (
    RunContext,
    RunCancelled,
    current_run as current_run_ctx,
    finalize_cancelled,
    maybe_checkpoint,
    reset_run_context,
    set_run_context,
)

logger = logging.getLogger(__name__)
_http = HttpFetcher()
_camoufox = CamoufoxFetcher()


def new_run_state(query: str, region: str | None) -> dict:
    """Mutable per-run counters; becomes the run's `stats` JSONB at the end."""
    return {
        "query": query,
        "region": region,
        "sources_found": 0,  # total registered (new + existing) this run
        "sources_new": 0,
        "sources_existing": 0,
        "rejected": 0,
        "reasons": [],  # human-readable samples for query reformulation
        "queries_tried": [],
        "serp_urls": 0,  # R11: raw URLs returned by search providers
        "urls_fetched": 0,
        "camoufox_fallbacks": 0,
        "junk_prefiltered": 0,
        "classifier_rejected": 0,  # R11: strict-pass boolean rejections
        "classifier_confidences_rejected": [],  # R11: for the histogram
        "classifier_relaxed_retry": False,  # R11: relaxed pass ran
        "relaxed_accepted": 0,  # R11: sources accepted only by the relaxed pass
        "region_expanded_from_city": None,  # R11: {"city", "region"} or None
        "rejection_reasons": Counter(),
        "seed_sites_proposed": 0,
        "seed_sites_verified": 0,
        "suppliers_partial": 0,
        "suppliers_full": 0,
        # R6A crawl plan (merged in by record_enrich_stats from the crawl jobs)
        "malformed_json": 0,  # qwen4 matrix: unparseable structured outputs, all stages
        "crawl_pages_fetched": 0,
        "crawl_batches": 0,
        "crawl_batch_fallbacks": 0,
        "crawl_extractions": 0,
        # R6B subagent crawler (merged in by record_enrich_stats; all zero
        # unless ENABLE_SUBAGENT_CRAWL is on)
        "subagent_iterations": 0,
        "subagent_pages_fetched": 0,
        "subagent_browser_renders": 0,
        "subagent_planner_calls": 0,
        "subagent_planner_fallbacks": 0,
        "suppliers_multi_category": 0,  # R2: filled by enrich via record_enrich_stats
        "unmapped_categories": {},  # R2: string -> count, merged by enrich
        "contacts_with_role": 0,  # R7: filled by enrich via record_enrich_stats
        "suppliers_with_multiple_locations": 0,  # R1: filled by enrich
        "offers_manual": 0,  # R3: offers are API-created; logged here for the series
        "second_hop_triggered": 0,
        "second_hop_success": 0,
        # R11: per-round diagnosis (searched/prefiltered/classified counts),
        # published as stats.diagnosis
        "diagnosis_rounds": [],
    }


def new_round_diag(round_no: int | str, queries: list[str]) -> dict:
    """Per-round counters for stats.diagnosis (R11)."""
    return {
        "round": round_no,
        "queries": list(queries),
        "serp_urls": 0,
        "junk_prefiltered": 0,
        "fetch_failed": 0,
        "classifier_rejected": 0,
        "llm_unparseable": 0,
        "accepted_new": 0,
        "accepted_existing": 0,
        "relaxed_retry": False,
        "relaxed_accepted": 0,
        "relaxed_still_rejected": 0,
    }


_CONF_BINS = ("0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0")


def _confidence_histogram(confidences: list[float]) -> dict[str, int]:
    """Where the strict pass's rejected confidences landed (R11 diagnosis)."""
    hist = {b: 0 for b in _CONF_BINS}
    hist["unknown"] = 0
    for c in confidences:
        if not isinstance(c, (int, float)) or c < 0:
            hist["unknown"] += 1
        else:
            hist[_CONF_BINS[min(int(c * 5), 4)]] += 1
    return hist


def _verdict_confidence(verdict: dict) -> float | None:
    try:
        c = float(verdict.get("confidence"))
    except (TypeError, ValueError):
        return None
    return c if 0.0 <= c <= 1.0 else None


def finalize_stats(state: dict, started_ms: float, llm_usage: dict | None) -> dict:
    """Compact JSON-serializable stats blob for discovery_runs.stats."""
    raw_keys = {"query", "region", "reasons"}
    # the two raw inputs below are published in structured form under diagnosis
    published = {"classifier_confidences_rejected", "diagnosis_rounds"}
    stats = {k: v for k, v in state.items() if k not in raw_keys | published}
    stats["rejection_reasons"] = dict(state["rejection_reasons"].most_common(10))
    stats["duration_ms"] = int((time.monotonic() - started_ms) * 1000)
    # R11 diagnosis block: per-round funnel + where rejected confidences landed.
    stats["diagnosis"] = {
        "rounds": state.get("diagnosis_rounds", []),
        "classifier_rejected_confidence_histogram": _confidence_histogram(
            state.get("classifier_confidences_rejected", [])
        ),
    }
    if llm_usage is not None:
        stats["llm"] = llm_usage
    return stats


_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)

# Sites that will never be supplier sources — prefiltered before the LLM sees
# them, so classifier calls and search rounds are not wasted on junk.
_JUNK_HOSTS = {
    "youtube.com",
    "youtu.be",
    "wikipedia.org",
    "wikimedia.org",
    "scribd.com",
    "dzen.ru",
    "zen.yandex.ru",
    "vk.com",
    "ok.ru",
    "facebook.com",
    "instagram.com",
    "t.me",
    "telegram.org",
    "twitter.com",
    "x.com",
    "yandex.",
    "google.",
    "bing.com",
    "duckduckgo.com",
    "mojeek.com",
    "multiurok.ru",
    "infourok.ru",
    "yaklass.by",
    "yaklass.ru",
    "ashi.ru",
    "academia.edu",
    "researchgate.net",
    "pinterest.",
    "tiktok.com",
    "reddit.com",
    "habr.com",
    "pikabu.ru",
    "livejournal.com",
}
_JUNK_SUFFIXES = (".pdf", ".doc", ".docx", ".ppt", ".pptx", ".xls", ".xlsx")

QUERY_REFORM_SYSTEM = """You improve web-search queries for finding food-supplier websites
(wholesale food, ingredients, packaging distributors) in RU/BY/KZ.
Given the original query and why previous results were rejected, produce diverse reformulations:
synonyms (опт, оптом, база, дистрибьютор, производитель, снабжение), specific product categories,
B2B catalogs, regional terms. Mix Russian and, occasionally, English queries.
Return STRICT JSON: {"queries": ["...", "..."]}."""


def is_junk_url(url: str) -> str | None:
    """Return a rejection reason if the URL is definitely not a supplier page."""
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return "unparseable url"
    if host.endswith(_JUNK_SUFFIXES):  # rare but possible: file.jpg host
        return f"junk file host: {host}"
    if any(
        host == d or (d.endswith(".") and host.startswith(d)) or host.endswith("." + d)
        for d in _JUNK_HOSTS
    ):
        return f"junk domain: {host}"
    if url.lower().split("?", 1)[0].endswith(_JUNK_SUFFIXES):
        return f"non-html document: {host}"
    return None


def _extract_urls_ddg(html: str, limit: int) -> list[str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    urls: list[str] = []
    for a in soup.select("a.result__a, a.result-link"):
        href = a.get("href") or ""
        # DDG lite wraps results in /l/?uddg=<urlencoded>
        if "duckduckgo.com/l/" in href and "uddg=" in href:
            from urllib.parse import parse_qs, urlparse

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
    from urllib.parse import parse_qs, urlparse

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
    """Search via the provider chain; returns raw candidate URLs.

    When ENABLE_CAMOUFOX is on, stealth-browser providers run first — they
    defeat the bot challenges that gate plain httpx (DDG returns 202, Bing
    serves junk). The httpx providers stay as cheap fallbacks.
    """
    from urllib.parse import quote_plus

    # Note: Bing ignores `site:` OR-syntax, so it gets a plain query.
    region_part = f" {region}" if region else ""
    ddg_q = f"{query} поставщик {region or ''} site:.ru OR site:.by OR site:.kz".strip()
    bing_q = f"{query} оптовый поставщик продукты питание {region_part} купить оптом".strip()

    browser_providers: list[tuple[str, str, Callable[[str, int], list[str]]]] = [
        # DDG lite renders in a real browser where the http endpoint 202s us.
        (
            "camoufox-ddg-lite",
            f"https://lite.duckduckgo.com/lite/?q={quote_plus(ddg_q)}",
            _extract_urls_ddg,
        ),
        (
            "camoufox-bing",
            f"https://www.bing.com/search?q={quote_plus(bing_q)}&setlang=ru&cc=RU",
            _extract_urls_bing,
        ),
    ]
    http_providers: list[tuple[str, str, dict, Callable[[str, int], list[str]]]] = [
        (
            "ddg-html",
            "https://html.duckduckgo.com/html/",
            {"data": {"q": ddg_q}},
            _extract_urls_ddg,
        ),
        (
            "ddg-lite",
            "https://lite.duckduckgo.com/lite/",
            {"data": {"q": ddg_q}},
            _extract_urls_ddg,
        ),
        (
            "bing-html",
            "https://www.bing.com/search",
            {"params": {"q": bing_q, "setlang": "ru", "cc": "RU"}},
            _extract_urls_bing,
        ),
    ]

    urls: list[str] = []
    if settings.ENABLE_CAMOUFOX:
        for name, url, extractor in browser_providers:
            try:
                doc = await _camoufox.fetch(url)
            except Exception as e:
                logger.warning("discovery: search fetch failed provider=%s err=%s", name, e)
                continue
            urls = extractor(doc.html, settings.DISCOVER_MAX_URLS_PER_RUN)
            if urls:
                logger.info("discovery: search provider ok provider=%s urls=%d", name, len(urls))
                return urls
            logger.warning("discovery: search returned no anchors provider=%s", name)

    for name, endpoint, kw, extractor in http_providers:
        try:
            doc = await _http._client.post(  # type: ignore[attr-defined]
                endpoint,
                headers={"User-Agent": _UA},
                **kw,
            )
        except Exception as e:
            logger.warning("discovery: search fetch failed provider=%s err=%s", name, e)
            continue
        if doc.status_code != 200:
            logger.warning(
                "discovery: search anomaly provider=%s status=%d (bot challenge?)",
                name,
                doc.status_code,
            )
            continue
        urls = extractor(doc.text, settings.DISCOVER_MAX_URLS_PER_RUN)
        if urls:
            logger.info("discovery: search provider ok provider=%s urls=%d", name, len(urls))
            break
        logger.warning("discovery: search returned no anchors provider=%s", name)
    return urls


async def _fetch_page(url: str, run_id: str, state: dict | None = None):
    """Fetch a candidate page; fall back to the stealth browser when the site
    blocks or short-changes plain httpx (403/challenge pages, JS-only content)."""
    doc = None
    try:
        doc = await _http.fetch(url)
    except Exception as e:
        logger.info("discovery[%s]: stage=fetch httpx failed url=%s err=%s", run_id, url, e)
    if doc is not None and doc.status == 200 and len(doc.html) >= 1000:
        return doc
    if settings.ENABLE_CAMOUFOX:
        if state is not None:
            state["camoufox_fallbacks"] += 1
        reason = f"status={doc.status}" if doc is not None else "transport error"
        logger.info(
            "discovery[%s]: stage=fetch falling back to camoufox url=%s reason=%s",
            run_id,
            url,
            reason,
        )
        try:
            cdoc = await _camoufox.fetch(url)
            if len(cdoc.html) >= 200:
                return cdoc
        except Exception as e:
            logger.info("discovery[%s]: stage=fetch camoufox failed url=%s err=%s", run_id, url, e)
    return doc


async def generate_queries(
    original: str, region: str | None, rejected_sample: list[str], count: int, client=None
) -> list[str]:
    """LLM reformulations of the search query based on what was rejected."""
    prompt = (
        f"Original query: {original!r}\nRegion: {region or 'any'}\n"
        f"Previous results were rejected, sample reasons:\n"
        + "\n".join(f"- {r[:160]}" for r in rejected_sample[:8])
        + f"\n\nProduce {count} NEW, diverse search queries likely to hit actual "
        "food-supplier websites (avoid what was rejected)."
    )
    result = await (client or llm).chat_json(
        "classifier", QUERY_REFORM_SYSTEM, prompt, max_tokens=400
    )
    if not result.ok:
        logger.warning("discovery: query reformulation failed: %s", result.error)
        return []
    raw = result.data.get("queries")
    queries = (
        [q.strip() for q in raw if isinstance(q, str) and q.strip()]
        if isinstance(raw, list)
        else []
    )
    logger.info("discovery: reformulated queries=%s", queries)
    return queries[:count]


async def _process_candidates(
    db,
    run_id: str,
    urls: list[str],
    seen: set[str],
    state: dict,
    client=None,
    diag: dict | None = None,
) -> None:
    """Fetch + (prefilter) + classify each unseen URL; mutates state/seen.

    `diag` (R11) is the current round's stats.diagnosis entry; when omitted a
    scratch dict is used (tests call this directly). When every classified
    candidate is rejected but the SERP was non-empty, one relaxed-threshold
    classification pass runs per candidate (DISCOVER_CLASSIFIER_MIN_CONFIDENCE).
    """
    diag = diag if diag is not None else {}
    diag["serp_urls"] = diag.get("serp_urls", 0) + len(urls)
    state["serp_urls"] += len(urls)
    sources_before = state["sources_found"]
    existing_before = state["sources_existing"]
    relaxable: list[tuple[str, Any]] = []  # (url, fetched page) the strict pass rejected
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        junk = is_junk_url(u)
        if junk:
            state["rejected"] += 1
            state["junk_prefiltered"] += 1
            diag["junk_prefiltered"] = diag.get("junk_prefiltered", 0) + 1
            state["reasons"].append(f"{u}: {junk}")
            state["rejection_reasons"][junk.split(":")[0]] += 1
            logger.info("discovery[%s]: stage=prefilter rejected url=%s reason=%s", run_id, u, junk)
            continue
        state["urls_fetched"] += 1
        try:
            page = await _fetch_page(u, run_id, state)
        except Exception as e:
            logger.info("discovery[%s]: stage=fetch failed url=%s err=%s", run_id, u, e)
            state["rejected"] += 1
            diag["fetch_failed"] = diag.get("fetch_failed", 0) + 1
            state["reasons"].append(f"fetch failed: {u}")
            state["rejection_reasons"]["fetch failed"] += 1
            continue
        if page is None:
            state["rejected"] += 1
            diag["fetch_failed"] = diag.get("fetch_failed", 0) + 1
            state["reasons"].append(f"fetch failed: {u}")
            state["rejection_reasons"]["fetch failed"] += 1
            continue
        # R18: checkpoint before every LLM call (cancel + heartbeat)
        await maybe_checkpoint("classify")
        try:
            result = await (client or llm).chat_json(
                "classifier",
                CLASSIFY_SYSTEM,
                f"URL: {u}\n\nPAGE:\n{page.html[:4000]}",
                max_tokens=256,
            )
        except LLMError as e:
            logger.error("discovery[%s]: stage=classify failed url=%s err=%s", run_id, u, e)
            state["rejected"] += 1
            state["reasons"].append(f"classifier error: {e}")
            continue
        if not result.ok:
            logger.error(
                "discovery[%s]: stage=classify unparseable url=%s mode=%s err=%s",
                run_id,
                u,
                result.mode,
                result.error,
            )
            state["rejected"] += 1
            diag["llm_unparseable"] = diag.get("llm_unparseable", 0) + 1
            state["reasons"].append(f"unparseable LLM output: {u}")
            state["rejection_reasons"]["unparseable LLM output"] += 1
            continue
        verdict = result.data
        if not verdict.get("is_supplier_page"):
            reason = verdict.get("reason") or "no reason given"
            conf = _verdict_confidence(verdict)
            logger.info(
                "discovery[%s]: stage=classify rejected url=%s confidence=%s reason=%s",
                run_id,
                u,
                conf,
                reason,
            )
            state["rejected"] += 1
            state["classifier_rejected"] += 1
            diag["classifier_rejected"] = diag.get("classifier_rejected", 0) + 1
            state["classifier_confidences_rejected"].append(conf if conf is not None else -1)
            state["reasons"].append(f"{u}: {reason}")
            state["rejection_reasons"]["classifier rejected"] += 1
            relaxable.append((u, page))
            continue
        if await _register_candidate(db, run_id, u, verdict, state, client=client):
            diag["accepted_new"] = diag.get("accepted_new", 0) + 1
        else:
            diag["accepted_existing"] = diag.get("accepted_existing", 0) + 1

    # R11: the strict pass rejected everything the SERP offered — one lenient
    # re-classification per candidate before the round is written off.
    if (
        relaxable
        and state["sources_found"] == sources_before
        and state["sources_existing"] == existing_before
    ):
        await _relaxed_classify(db, run_id, relaxable, state, diag, client=client)


RELAXED_RETRY_HINT = (
    " Re-evaluate leniently: a real food-industry company page (any product or "
    "industry hints, contacts) should be accepted even if it looks thin."
)


async def _relaxed_classify(
    db, run_id: str, relaxable: list, state: dict, diag: dict, client=None
) -> None:
    """Second-chance pass: accept when `is_supplier_page` OR confidence >=
    DISCOVER_CLASSIFIER_MIN_CONFIDENCE. Records stats.classifier_relaxed_retry."""
    min_conf = settings.DISCOVER_CLASSIFIER_MIN_CONFIDENCE
    state["classifier_relaxed_retry"] = True
    diag["relaxed_retry"] = True
    logger.info(
        "discovery[%s]: stage=classify relaxed retry over %d candidates (min_confidence=%.2f)",
        run_id,
        len(relaxable),
        min_conf,
    )
    for u, page in relaxable:
        try:
            result = await (client or llm).chat_json(
                "classifier",
                CLASSIFY_SYSTEM,
                f"URL: {u}\n\nPAGE:\n{page.html[:4000]}" + RELAXED_RETRY_HINT,
                max_tokens=256,
            )
        except LLMError as e:
            logger.info("discovery[%s]: stage=classify relaxed error url=%s err=%s", run_id, u, e)
            diag["relaxed_still_rejected"] = diag.get("relaxed_still_rejected", 0) + 1
            continue
        if not result.ok:
            diag["relaxed_still_rejected"] = diag.get("relaxed_still_rejected", 0) + 1
            continue
        verdict = result.data
        conf = _verdict_confidence(verdict) or 0.0
        accepted = bool(verdict.get("is_supplier_page")) or conf >= min_conf
        logger.info(
            "discovery[%s]: stage=classify relaxed url=%s boolean=%s confidence=%.2f accepted=%s",
            run_id,
            u,
            verdict.get("is_supplier_page"),
            conf,
            accepted,
        )
        if not accepted:
            diag["relaxed_still_rejected"] = diag.get("relaxed_still_rejected", 0) + 1
            continue
        if await _register_candidate(db, run_id, u, verdict, state, client=client):
            diag["relaxed_accepted"] = diag.get("relaxed_accepted", 0) + 1
            state["relaxed_accepted"] += 1


async def _register_candidate(
    db, run_id: str, u: str, verdict: dict, state: dict, client=None
) -> bool:
    """Register an accepted candidate; True when NEW, False when already known."""
    src = await register_discovered_source(db, base_url=u, discovered_from=state["query"])
    if src:
        # Commit before enqueue: the crawl job can be picked up within
        # milliseconds (local Redis), and crawl_jobs.source_id has an FK to
        # sources. If the row is still uncommitted, the job dies on
        # ForeignKeyViolation — and arq does not retry failed jobs, so the
        # source would silently never be crawled by this run.
        await db.commit()
        state["sources_found"] += 1
        state["sources_new"] += 1
        hints = [
            h for h in (verdict.get("category_hints") or []) if isinstance(h, str) and h.strip()
        ]
        logger.info(
            "discovery[%s]: stage=register accepted new url=%s source_id=%s (%d/%d) "
            "category_hints=%s",
            run_id,
            u,
            src.id,
            state["sources_found"],
            settings.DISCOVER_TARGET_SOURCES,
            hints or "[]",
        )
        await queue.enqueue(
            CRAWL_REQUESTS,
            {
                "url": u,
                "source_id": str(src.id),
                "run_id": run_id,
                "category_hints": hints,
            },
        )
        logger.info("discovery[%s]: stage=enqueue crawl url=%s", run_id, u)
        return True
    # URL already registered as a source by a previous run: not a bug,
    # and the UI must say "already known" instead of a silent 0/0.
    state["sources_found"] += 1
    state["sources_existing"] += 1
    logger.info("discovery[%s]: stage=register existing url=%s", run_id, u)
    return False


SEED_SITES_SYSTEM = """You suggest real, currently operating food-supplier company websites
for RU/BY/KZ: wholesale food DISTRIBUTORS with online B2B product catalogs, food-industry
ingredient/packaging suppliers. Prefer lesser-known regional trading companies over famous
consumer brands — their corporate homepages are NOT useful here. Only official corporate
domains that actually exist. Do NOT invent plausible-sounding domains.
Return STRICT JSON: {"domains": ["example.com", "..."]}."""


async def generate_seed_sites(region: str | None, count: int, client=None) -> list[str]:
    """LLM-proposed supplier domains, used when search engines yield nothing.

    Invented/hallucinated domains are filtered naturally: they fail to fetch or
    fail the classifier, and nothing is registered.
    """
    prompt = (
        f"List {count} real wholesale food supplier / food producer corporate website "
        f"domains in region {region or 'RU/BY/KZ'}. Prefer companies with online B2B catalogs."
    )
    result = await (client or llm).chat_json(
        "classifier", SEED_SITES_SYSTEM, prompt, max_tokens=300
    )
    if not result.ok:
        logger.warning("discovery: seed-site generation failed: %s", result.error)
        return []
    raw = result.data.get("domains")
    domains = (
        [
            re.sub(r"^(https?://)?(www\.)?", "", d.strip().lower()).rstrip("/")
            for d in raw
            if isinstance(d, str) and d.strip()
        ]
        if isinstance(raw, list)
        else []
    )
    domains = [d for d in domains if d and "." in d][:count]
    logger.info("discovery: LLM seed sites=%s", domains)
    return domains


async def try_seed_sites(db, run_id: str, state: dict, seen: set[str], client=None) -> None:
    # R18: the seed phase heartbeats and honours the cancel token
    await maybe_checkpoint("seed")
    """Verify LLM-suggested supplier domains by fetching + classifying homepages."""
    domains = await generate_seed_sites(
        state["region"],
        settings.DISCOVER_QUERIES_PER_ROUND * 2,
        client=client,
    )
    state["seed_sites_proposed"] += len(domains)
    urls = [f"https://{d}" for d in domains]
    verified_before = state["sources_found"]
    diag = new_round_diag("seed_sites", urls)
    state["diagnosis_rounds"].append(diag)
    logger.info("discovery[%s]: stage=seed-sites verifying %d domains", run_id, len(urls))
    await _process_candidates(db, run_id, urls, seen, state, client=client, diag=diag)
    state["seed_sites_verified"] += state["sources_found"] - verified_before


async def run_discovery(run_id: str):
    started_ms = time.monotonic()
    start_usage_tracking()
    async with SessionLocal() as db:
        run = await db.get(DiscoveryRun, run_id)
        if not run:
            stop_usage_tracking()
            return
        model = settings.LLM_MODEL_CLASSIFIER or settings.LLM_MODEL
        logger.info(
            "discovery[%s]: stage=collect query=%r region=%r provider=%s model=%s "
            "max_rounds=%d target=%d",
            run_id,
            run.query,
            run.region,
            settings.LLM_BASE_URL,
            model,
            settings.DISCOVER_MAX_ROUNDS,
            settings.DISCOVER_TARGET_SOURCES,
        )
        run.status = "running"
        await db.commit()

        # R15: runtime settings live in every process — refresh at job start so
        # this run uses the admin's current knobs (e.g. classifier threshold).
        from app.core.runtime import refresh_runtime_settings

        await refresh_runtime_settings()
        logger.info(
            "discovery[%s]: runtime settings classifier_min_confidence=%s max_rounds=%d",
            run_id,
            settings.DISCOVER_CLASSIFIER_MIN_CONFIDENCE,
            settings.DISCOVER_MAX_ROUNDS,
        )

        # R18: cancellation + heartbeat context travels with the whole job
        ctx = RunContext(run_id)
        ctx_token = set_run_context(ctx)
        try:

            # R4: user-owned runs run on the user's LLM key; scheduled runs on the
            # system key. Budget exhaustion fails the run loudly (no silent switch).
            try:
                client, config = await resolve_client(db, run.user_id, task="discovery")
            except BYOBudgetExceeded as e:
                run.status = "failed"
                run.stats = {"error": str(e), "byo_budget_exceeded": True}
                run.finished_at = datetime.now(UTC)
                await db.commit()
                stop_usage_tracking()
                logger.error("discovery[%s]: BYO budget exceeded: %s", run_id, e)
                return
            if config is not None:
                logger.info(
                    "discovery[%s]: using user-owned LLM config %s (%s)",
                    run_id,
                    config.id,
                    config.model,
                )

            seen: set[str] = set()
            state = new_run_state(run.query, run.region)
            if config is not None:
                state["byo_key"] = True  # attribution: this run burned the user's tokens
            # R11: "карамель Орша" names a city but no region — expand it once so
            # every SERP query (and its reformulations) carries the region term.
            effective_query, expansion = expand_city_region(run.query)
            if expansion:
                state["region_expanded_from_city"] = expansion
                logger.info(
                    "discovery[%s]: stage=expand city=%s -> region=%s (effective_query=%r)",
                    run_id,
                    expansion["city"],
                    expansion["region"],
                    effective_query,
                )
            queries = [effective_query]
            rounds_done = 0
            for round_no in range(1, settings.DISCOVER_MAX_ROUNDS + 1):
                # R18: cancel is observed BETWEEN ROUNDS
                await maybe_checkpoint("collect")
                rounds_done = round_no
                round_rejected_before = state["rejected"]
                round_sources_before = state["sources_found"]
                diag = new_round_diag(round_no, queries)
                state["diagnosis_rounds"].append(diag)
                for qi, q in enumerate(queries, 1):
                    logger.info(
                        "discovery[%s]: round=%d query=%d/%d %r", run_id, round_no, qi, len(queries), q
                    )
                    try:
                        urls = await _candidate_urls(q, run.region)
                    except Exception as e:
                        logger.exception("discovery[%s]: stage=collect failed: %s", run_id, e)
                        urls = []
                    logger.info(
                        "discovery[%s]: stage=collect done round=%d query=%r urls=%d",
                        run_id,
                        round_no,
                        q,
                        len(urls),
                    )
                    await _process_candidates(db, run_id, urls, seen, state, client=client, diag=diag)
                    if state["sources_found"] >= settings.DISCOVER_TARGET_SOURCES:
                        break
                state["queries_tried"].extend(queries)

                logger.info(
                    "discovery[%s]: round=%d done accepted=%d rejected=%d total_sources=%d/%d "
                    "diag=%s",
                    run_id,
                    round_no,
                    state["sources_found"] - round_sources_before,
                    state["rejected"] - round_rejected_before,
                    state["sources_found"],
                    settings.DISCOVER_TARGET_SOURCES,
                    {k: v for k, v in diag.items() if k != "queries"},
                )
                if state["sources_found"] >= settings.DISCOVER_TARGET_SOURCES:
                    break
                if round_no < settings.DISCOVER_MAX_ROUNDS:
                    await maybe_checkpoint("classify")
                    queries = await generate_queries(
                        effective_query,
                        run.region,
                        state["reasons"],
                        settings.DISCOVER_QUERIES_PER_ROUND,
                    )
                    if not queries:
                        logger.warning("discovery[%s]: no reformulated queries; stopping", run_id)
                        break

            # Search engines exhausted and still nothing usable: ask the LLM for known
            # supplier domains directly and verify them (fetch + classify).
            if state["sources_found"] < settings.DISCOVER_TARGET_SOURCES:
                await try_seed_sites(db, run_id, state, seen, client=client)

            if state["sources_found"] == 0:
                logger.warning(
                    "discovery[%s]: stage=summary sources_found=0 rounds=%d candidates=%d "
                    "rejected=%d reasons=%s",
                    run_id,
                    settings.DISCOVER_MAX_ROUNDS,
                    len(seen),
                    state["rejected"],
                    "; ".join(state["reasons"][:10]) or "none",
                )
            else:
                logger.info(
                    "discovery[%s]: stage=summary sources_found=%d new=%d existing=%d "
                    "candidates=%d rejected=%d",
                    run_id,
                    state["sources_found"],
                    state["sources_new"],
                    state["sources_existing"],
                    len(seen),
                    state["rejected"],
                )

            # R18: last heartbeat marks the finalize phase (no raise past here)
            _ctx = current_run_ctx()
            if _ctx is not None:
                await _ctx.heartbeat("finalize")
            run.sources_found = state["sources_found"]
            run.sources_new = state["sources_new"]
            run.sources_existing = state["sources_existing"]
            run.stats = finalize_stats(state, started_ms, stop_usage_tracking())
            run.stats["rounds"] = rounds_done
            run.status = "done"
            run.finished_at = datetime.now(UTC)
            await db.commit()
            logger.info("discovery[%s]: stats=%s", run_id, run.stats)

        except RunCancelled as e:
            # R18: the cancel token was observed — finalize in a FRESH session
            # (the mid-flight session may hold row locks); one log line total.
            stop_usage_tracking()
            await finalize_cancelled(run_id, e.phase, e.reason)
            return
        finally:
            reset_run_context(ctx_token)