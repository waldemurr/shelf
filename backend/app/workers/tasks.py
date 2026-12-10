from __future__ import annotations

import json
import logging

from app.ai.client import llm, start_usage_tracking, stop_usage_tracking
from app.ai.prompts import EXTRACT_SCHEMA, EXTRACT_SYSTEM, SINGLE_EXTRACT_JSON_SCHEMA
from app.ai.resolver import BYOBudgetExceeded, resolve_client
from app.core.config import settings
from app.db.models import CrawlJob
from app.db.session import SessionLocal
from app.fetchers.camoufox import CamoufoxFetcher
from app.fetchers.http import HttpFetcher
from app.workers.pipeline import (
    count_role_contacts,
    count_supplier_categories,
    count_supplier_locations,
    record_enrich_stats,
    supplier_field_count,
    upsert_supplier_from_extraction,
)
from app.workers.run_context import (
    RunContext,
    RunCancelled,
    finalize_cancelled,
    maybe_checkpoint,
    reset_run_context,
    set_run_context,
)

logger = logging.getLogger(__name__)

_http = HttpFetcher()
_camoufox = CamoufoxFetcher()


def _pick_fetcher(enable_camoufox: bool):
    return _camoufox if (enable_camoufox and settings.ENABLE_CAMOUFOX) else _http


async def job_crawl(ctx, payload: dict):
    from app.core.runtime import refresh_runtime_settings

    await refresh_runtime_settings()  # R15: admin knobs apply per job
    url = payload["url"]
    enable_cf = payload.get("camoufox", False)
    fetcher = _pick_fetcher(enable_cf)
    doc = await fetcher.fetch(url)
    async with SessionLocal() as db:
        db.add(
            CrawlJob(
                source_id=payload.get("source_id"),
                status="done",
                payload={"url": url, "status": doc.status},
                attempts=1,
            )
        )
        await db.commit()
    # R6A: crawl plan — work the whole domain politely (sitemap discovery,
    # pagination, per-domain concurrency/jitter/timeouts, page budgets,
    # batch extraction with per-page fallback). Deep-page extractions are
    # upserted by the plan itself and their stats merge into the run; the
    # entry page keeps its normal enrich chain below (second-hop logic).
    # R6B: when ENABLE_SUBAGENT_CRAWL is on, the deep crawl is handed to an
    # ISOLATED arq job whose LLM planner picks pages iteratively — this job
    # stays responsive and the subagent has its own budgets.
    run_id = payload.get("run_id")
    if (
        run_id
        and settings.ENABLE_SUBAGENT_CRAWL
        and doc.status == 200
        and len(doc.html) >= 1000
    ):
        from app.queue.redis_arq import queue as _q
        from app.queue.topics import SUBAGENT_CRAWL

        await _q.enqueue(
            SUBAGENT_CRAWL,
            {
                "url": url,
                "html": doc.html[:200_000],
                "run_id": run_id,
                "source_id": payload.get("source_id"),
                "category_hints": payload.get("category_hints") or [],
            },
        )
    elif run_id and doc.status == 200 and len(doc.html) >= 1000:
        from app.workers.crawl_plan import run_crawl_plan
        # R4: user-owned runs extract on the user's key here too; an exhausted
        # budget skips the auxiliary plan (the enrich job below fails the run
        # loudly, so the budget rule stays enforced).
        plan_client = None
        plan_allowed = True
        try:
            from app.ai.resolver import resolve_client
            from app.db.models import DiscoveryRun

            async with SessionLocal() as rdb:
                run = await rdb.get(DiscoveryRun, run_id)
                run_user = run.user_id if run else None
            async with SessionLocal() as rdb:
                plan_client, _cfg = await resolve_client(rdb, run_user, task="extraction")
        except BYOBudgetExceeded:
            logger.info("crawl: BYO budget exceeded; skipping plan url=%s", url)
            plan_allowed = False
        except Exception as e:
            logger.warning("crawl: BYO client resolution failed (%s); plan on system key", e)
            plan_client = None
        if plan_allowed:
            # usage tracking wraps the plan so its malformed_json counter
            # (batch extraction quality, qwen4 matrix) lands in run stats
            start_usage_tracking()
            try:
                plan_stats = await run_crawl_plan(
                    url, doc.html, run_id=run_id,
                    hints=payload.get("category_hints") or [], client=plan_client,
                )
            except Exception as e:
                stop_usage_tracking()
                logger.warning("crawl: plan failed url=%s err=%s", url, e)
            else:
                plan_usage = stop_usage_tracking()
                if plan_stats:
                    await record_enrich_stats(run_id, plan_stats)
                if plan_usage and plan_usage.get("calls"):
                    try:
                        await record_enrich_stats(run_id, {
                            "malformed_json": plan_usage.get("malformed_json", 0),
                            "tool_call_schema_failures":
                                plan_usage.get("tool_call_schema_failures", 0),
                            "llm_crawl": {
                                "calls": plan_usage["calls"],
                                "tokens_in": plan_usage["tokens_in"],
                                "tokens_out": plan_usage["tokens_out"],
                                "errors": plan_usage["errors"],
                                "malformed_json": plan_usage.get("malformed_json", 0),
                            },
                        })
                    except Exception as e:
                        logger.warning("crawl: plan usage merge failed run_id=%s err=%s", run_id, e)
    # chain: hand off to extraction (run_id carried so enrich can update run stats;
    # category_hints from the classifier let a category-less homepage still map
    # onto the taxonomy)
    from app.queue.redis_arq import queue
    from app.queue.topics import SUPPLIER_ENRICH

    await queue.enqueue(
        SUPPLIER_ENRICH,
        {
            "url": url,
            "html": doc.html[:200_000],
            "run_id": payload.get("run_id"),
            "source_id": payload.get("source_id"),
            "category_hints": payload.get("category_hints") or [],
        },
    )


async def job_crawl_result(ctx, payload: dict):
    return {"ok": True}


async def job_subagent_crawl(ctx, payload: dict):
    """R6B: isolated planner-driven crawl for one supplier domain (see
    app/workers/subagent.py). Runs in its own arq job with its own budgets
    so a pathological site cannot stall the enrich queue. Same stats/upsert
    contract as the R6A plan; user-owned runs spend the user's BYO key, and
    an exhausted budget skips the subagent loudly."""
    url = payload["url"]
    run_id = payload.get("run_id")
    client = llm
    try:
        from app.ai.resolver import resolve_client
        from app.db.models import DiscoveryRun

        async with SessionLocal() as rdb:
            run = await rdb.get(DiscoveryRun, run_id)
            run_user = run.user_id if run else None
        async with SessionLocal() as rdb:
            client, _cfg = await resolve_client(rdb, run_user, task="extraction")
    except BYOBudgetExceeded:
        logger.error("subagent: BYO budget exceeded; skipping url=%s", url)
        return {"ok": False, "error": "byo_budget_exceeded"}
    except Exception as e:
        logger.warning("subagent: BYO client resolution failed (%s); system key", e)
        client = llm

    start_usage_tracking()
    try:
        from app.workers.subagent import run_subagent_crawl

        stats = await run_subagent_crawl(
            url,
            payload.get("html", ""),
            run_id=run_id,
            hints=payload.get("category_hints") or [],
            client=client,
        )
    except Exception:
        stop_usage_tracking()
        raise
    usage = stop_usage_tracking()
    if stats and run_id:
        try:
            await record_enrich_stats(run_id, stats)
        except Exception as e:
            logger.warning("subagent: stats merge failed run_id=%s err=%s", run_id, e)
    if usage and usage.get("calls") and run_id:
        try:
            await record_enrich_stats(run_id, {
                "malformed_json": usage.get("malformed_json", 0),
                "llm_crawl": {
                    "calls": usage["calls"],
                    "tokens_in": usage["tokens_in"],
                    "tokens_out": usage["tokens_out"],
                    "errors": usage["errors"],
                    "malformed_json": usage.get("malformed_json", 0),
                },
            })
        except Exception as e:
            logger.warning("subagent: usage merge failed run_id=%s err=%s", run_id, e)
    return {"ok": True, "stats": stats}


SECOND_HOP_MERGE_FIELDS = [
    "description",
    "region",
    "city",
    "website",
    "moq_text",
    "delivery_terms",
    "price_value",
    "price_currency",
    "price_unit",
]


def _merge_extraction(first: dict, second: dict) -> dict:
    """Non-destructive merge: first-hop values win when present (they came from
    the page the user would see); second hop fills gaps, unions lists."""
    merged = dict(first)
    for k in SECOND_HOP_MERGE_FIELDS:
        if not merged.get(k) and second.get(k):
            merged[k] = second.get(k)
    for k in ("contacts", "categories", "certificates"):
        a = merged.get(k) or []
        b = second.get(k) or []
        if isinstance(a, list) and isinstance(b, list):
            seen = {json.dumps(x, sort_keys=True, ensure_ascii=False) for x in a}
            merged[k] = a + [
                x for x in b if json.dumps(x, sort_keys=True, ensure_ascii=False) not in seen
            ]
    # a partial homepage completed by a deeper page is no longer partial
    if merged.get("partial") and second.get("partial") is False:
        merged["partial"] = False
    return merged


def _second_hop_paths() -> list[str]:
    return [p.strip() for p in settings.ENRICH_SECOND_HOP_PATHS.split(",") if p.strip()]


async def _second_hop_url(base_url: str) -> str | None:
    """First existing standard contact path on the same domain (HEAD-checked)."""
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    root = f"{parts.scheme or 'https'}://{parts.netloc}"
    for path in _second_hop_paths():
        url = root + path
        try:
            resp = await _http._client.head(url)  # type: ignore[attr-defined]
        except Exception:
            continue
        if resp.status_code == 200:
            return url
    return None


EXTRACT_TEXT_LIMIT = 12000


def page_text(html: str, limit: int = EXTRACT_TEXT_LIMIT) -> str:
    """Clean page text for the extraction prompt: script/style stripped.

    Feeding raw HTML head [truncated at N chars] made the model miss data that
    lives in page bodies/footers of large sites (branches in the footer, contact
    blocks below the fold) — e.g. yugopt.com's 10-branch list was invisible in
    the first 12k of 1MB markup. Falls back to raw slicing when cleaning yields
    almost nothing (JS-only dumps).
    """
    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()
        text = " ".join(soup.get_text(" ").split())
        if len(text) >= 200:
            return text[:limit]
    except Exception:
        pass
    return html[:limit]


async def _extract(url: str, text: str, client=None) -> dict | None:
    """One LLM extraction call; None when the output is unusable."""
    user_prompt = f"URL: {url}\n\nExtract per schema:\n{EXTRACT_SCHEMA}\n\nPAGE TEXT:\n{text}"
    # Real JSON schema (grammar-constrained decoding) — replaces the pseudo
    # EXTRACT_SCHEMA-as-grammar accident; qwen4 matrix A2/A4 showed 100% strict
    # parses with it. maxItems caps in the schema bound contact-directory
    # pages; 4000 leaves headroom under the caps (live: capped page ≈ 2.2k).
    result = await (client or llm).chat_json(
        "extraction", EXTRACT_SYSTEM, user_prompt, schema=SINGLE_EXTRACT_JSON_SCHEMA,
        max_tokens=4000,
    )
    if not result.ok:
        logger.error(
            "enrich: extraction unusable url=%s mode=%s err=%s", url, result.mode, result.error
        )
        return None
    return result.data


async def job_enrich(ctx, payload: dict):
    """R18: the enrich phase carries a RunContext too — cancel token observed
    before every extraction LLM call, heartbeats show phase=enrich."""
    run_id = payload.get("run_id")
    if not run_id:
        return await _job_enrich_inner(ctx, payload)
    rctx = RunContext(run_id, phase="enrich")
    token = set_run_context(rctx)
    try:
        return await _job_enrich_inner(ctx, payload)
    except RunCancelled as e:
        await finalize_cancelled(run_id, e.phase, e.reason)
        return {"ok": False, "cancelled": True}
    finally:
        reset_run_context(token)


async def _job_enrich_inner(ctx, payload: dict):
    from app.core.runtime import refresh_runtime_settings

    await refresh_runtime_settings()  # R15: admin knobs apply per job
    url = payload["url"]
    html = payload.get("html", "")
    run_id = payload.get("run_id")
    stats_delta: dict = {}
    model = settings.LLM_MODEL_EXTRACTION or settings.LLM_MODEL
    logger.info(
        "enrich: stage=extract url=%s provider=%s model=%s html_chars=%d",
        url,
        settings.LLM_BASE_URL,
        model,
        len(html),
    )

    start_usage_tracking()
    # R4: user-owned runs extract on the user's key; scheduled crawls use the
    # system key. Budget exhaustion skips enrichment loudly; resolution
    # infrastructure failures fall back to the system key (enrichment must not
    # break because the resolver is unreachable).
    client = llm
    if run_id:
        try:
            from app.db.models import DiscoveryRun

            async with SessionLocal() as rdb:
                run = await rdb.get(DiscoveryRun, run_id)
                run_user = run.user_id if run else None
            async with SessionLocal() as rdb:
                client, _cfg = await resolve_client(rdb, run_user, task="extraction")
        except BYOBudgetExceeded as e:
            stop_usage_tracking()
            logger.error("enrich: BYO budget exceeded url=%s err=%s", url, e)
            return {"ok": False, "error": "byo_budget_exceeded"}
        except Exception as e:
            logger.warning("enrich: BYO client resolution failed (%s); using system key", e)
            client = llm
    await maybe_checkpoint("enrich")  # R18: cancel/heartbeat before LLM call
    data = await _extract(url, page_text(html), client=client)
    if data is None:
        stop_usage_tracking()
        return {"ok": False}
    if not data.get("is_supplier_page", True):
        logger.info("enrich: not a supplier page url=%s confidence=%s", url, data.get("confidence"))
        stop_usage_tracking()
        return {"ok": False}

    # Homepage-only pages usually lack contacts/region: crawl one standard
    # contact path on the same domain and merge. At most one second hop —
    # the merged result is never re-enriched.
    fields = supplier_field_count(data)
    second_hop = None
    if settings.ENRICH_SECOND_HOP and fields < settings.ENRICH_MIN_FIELDS:
        second_hop = await _second_hop_url(url)
        if second_hop:
            stats_delta["second_hop_triggered"] = 1
            logger.info(
                "enrich: stage=second_hop url=%s fields=%d target=%s", url, fields, second_hop
            )
            try:
                doc = await _http.fetch(second_hop)
                if doc.status == 200:
                    await maybe_checkpoint("enrich")  # R18
                    more = await _extract(second_hop, page_text(doc.html), client=client)
                    if more and more.get("is_supplier_page", True):
                        data = _merge_extraction(data, more)
                        stats_delta["second_hop_success"] = 1
            except Exception as e:
                logger.warning("enrich: second_hop failed url=%s err=%s", second_hop, e)

    meta: dict = {"partial": bool(data.get("partial"))}
    if second_hop:
        meta["second_hop_url"] = second_hop

    # R2: classifier category hints (from discovery) are a prior for homepages
    # whose extraction found no product lines; union without duplication.
    hints = [h for h in (payload.get("category_hints") or []) if isinstance(h, str)]
    if hints:
        known = {c.lower() for c in (data.get("categories") or []) if isinstance(c, str)}
        data["categories"] = list(data.get("categories") or []) + [
            h for h in hints if h.lower() not in known
        ]

    async with SessionLocal() as db:
        supplier = await upsert_supplier_from_extraction(db, data, source_url=url, meta=meta)
        if supplier is not None:
            n_cats = await count_supplier_categories(db, supplier.id)
            n_role_contacts = await count_role_contacts(db, supplier.id)
            n_locations = await count_supplier_locations(db, supplier.id)
            unmapped = (supplier.meta or {}).get("unmapped_categories") or []
        else:
            n_cats, n_role_contacts, n_locations, unmapped = 0, 0, 0, []
        await db.commit()

    final_partial = bool(data.get("partial"))
    stats_delta["suppliers_partial" if final_partial else "suppliers_full"] = 1
    if n_cats >= 2:
        stats_delta["suppliers_multi_category"] = 1
    if unmapped:
        stats_delta["unmapped_categories"] = {u: 1 for u in unmapped}
    if n_role_contacts:
        stats_delta["contacts_with_role"] = n_role_contacts
    if n_locations >= 2:
        stats_delta["suppliers_with_multiple_locations"] = 1
    logger.info(
        "enrich source_id=%s stage=done fields=%d ok=true second_hop=%s final_partial=%s "
        "name=%r url=%s categories=%d unmapped=%d contacts_with_role=%d locations=%d",
        payload.get("source_id"),
        supplier_field_count(data),
        bool(second_hop),
        final_partial,
        data.get("name"),
        url,
        n_cats,
        len(unmapped),
        n_role_contacts,
        n_locations,
    )
    try:
        await record_enrich_stats(run_id, stats_delta)
    except Exception as e:
        logger.warning("enrich: stats update failed run_id=%s err=%s", run_id, e)
    # R4: attribute this job's LLM spend to the run's stats (merged additively)
    enrich_usage = stop_usage_tracking()
    if run_id and enrich_usage and enrich_usage.get("calls"):
        try:
            await record_enrich_stats(run_id, {
                "malformed_json": enrich_usage.get("malformed_json", 0),
                "tool_call_schema_failures": enrich_usage.get("tool_call_schema_failures", 0),
                "llm_enrich": {
                    "calls": enrich_usage["calls"],
                    "tokens_in": enrich_usage["tokens_in"],
                    "tokens_out": enrich_usage["tokens_out"],
                    "errors": enrich_usage["errors"],
                    "malformed_json": enrich_usage.get("malformed_json", 0),
                },
            })
        except Exception as e:
            logger.warning("enrich: usage merge failed run_id=%s err=%s", run_id, e)
    return {"ok": True}


async def job_discover(ctx, payload: dict):
    from app.workers.discovery import run_discovery

    await run_discovery(payload["run_id"])


async def job_index(ctx, payload: dict):
    return {"ok": True}


async def job_dlq(ctx, payload: dict):
    logger.error("dlq", extra={"payload": payload})


async def job_backup(ctx, payload: dict | None = None):
    """Scheduled pg_dump backup (arq cron inside the worker; see cron_jobs).

    Cron jobs are enqueued without a payload, hence the default. On-demand
    backups go through `python -m app.scripts.backup` instead.
    """
    from app.services.backup import run_backup

    result = await run_backup()
    return {"ok": True, "path": str(result.path), "size_bytes": result.size_bytes}
