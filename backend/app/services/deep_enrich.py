"""R13: targeted deep enrich of ONE supplier on explicit user request.

The agent tool `enrich_supplier` lands here. The run:

1. seeds from the supplier's website + source_url and the standard
   ENRICH_SECOND_HOP_PATHS contact pages;
2. fetches them politely (per-domain concurrency/jitter/timeouts via the R6A
   helpers) within a DEEP_ENRICH_MAX_PAGES budget;
3. discovers extra same-domain links on every fetched page and asks the cheap
   LLM to rank the DEEP_ENRICH_LLM_LINKS candidates most likely to contain
   contacts/about/locations — this is how the run escapes the default-path
   dead end of sites that hide their contacts under non-standard URLs;
4. repeats from the newly fetched pages while depth < DEEP_ENRICH_MAX_DEPTH
   (server-clamped to 2);
5. merges every usable extraction into the EXISTING card through the same
   pipeline the discovery enrich job uses (upsert_supplier_from_extraction:
   non-destructive, richer value wins, contacts dedupe on (type, value),
   locations union, categories union, unmapped kept on meta) — anything useful
   found along the way is kept, not filtered by the original query;
6. writes ONE supplier_card_history row with source="deep_enrich",
   initiator="agent" and full before/after snapshots;
7. bumps global counters (app_counters) so the work is SQL-observable.

Rate limits (per supplier and per user) live in the agent tool layer; this
module only does the work.
"""
from __future__ import annotations

import asyncio
import logging
import random
import uuid
from typing import Any
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import LLMError, llm
from app.core.config import settings
from app.db.models import AppCounter, Supplier
from app.db.session import SessionLocal
from app.fetchers.http import HttpFetcher
from app.workers.crawl_plan import batch_extract_pages, fetch_pages
from app.workers.pipeline import domain_of

_http = HttpFetcher(timeout=settings.CRAWL_PAGE_TIMEOUT_SECONDS)

# Counters use their own session factory so stats never roll back with the
# work transaction; tests point this at the scratch database.
_counter_session_factory = SessionLocal

logger = logging.getLogger(__name__)

DEEP_ENRICH_STAT_KEYS = (
    "deep_enrich_runs",
    "deep_enrich_pages_fetched",
    "deep_enrich_fields_added",
    "deep_enrich_llm_links_followed",
    "deep_enrich_success",
)

_ASSET_RE = ("", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".css", ".js", ".ico", ".pdf", ".zip", ".webp")


def clamp_depth(depth: int | None) -> int:
    """Server-side clamp: the admin panel may lower the knob, never raise the
    effective depth past 2 (hard cap, R13 decision)."""
    d = int(depth if depth is not None else settings.DEEP_ENRICH_MAX_DEPTH)
    return max(1, min(d, 2, max(1, settings.DEEP_ENRICH_MAX_DEPTH)))


def same_domain_links(html: str, base_url: str, limit: int = 40) -> list[tuple[str, str]]:
    """(url, anchor_text) candidates from one page: same-domain http(s) only,
    no assets/fragments/mailto/tel. Sorted by crawl score heuristics off —
    the LLM ranks; we only prefilter garbage."""
    base_domain = domain_of(base_url)
    if not base_domain or not html:
        return []
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        return []
    out: dict[str, str] = {}
    for a in soup.find_all("a", href=True):
        href = (a.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        url = urljoin(base_url, href)
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            continue
        if domain_of(url) != base_domain:
            continue
        low = parts.path.lower()
        if any(low.endswith(ext) for ext in _ASSET_RE if ext):
            continue
        text = " ".join((a.get_text() or "").split())[:80]
        if url not in out or (text and not out[url]):
            out[url] = text
    return list(out.items())[:limit]


_LINK_RANK_SYSTEM = (
    "You pick which pages of a company website most likely contain useful "
    "supplier information: CONTACTS (phones, emails, addresses, managers), "
    "ABOUT (what the company sells, regions, terms) and PRODUCT CATALOG "
    "(categories, price lists). You are given candidate links from ONE site. "
    'Return STRICT JSON: {"urls": ["...", ...]} — at most the requested number, '
    "best candidates first, only urls from the list."
)


async def rank_links_llm(
    links: list[tuple[str, str]], *, max_links: int | None = None, client=None
) -> list[str]:
    """Cheap-LLM ranking of same-domain candidates; returns at most
    DEEP_ENRICH_LLM_LINKS urls. An LLM failure degrades to heuristic order
    (contact-ish anchors first) — the run must survive a flaky model."""
    max_links = max_links or settings.DEEP_ENRICH_LLM_LINKS
    if not links or max_links <= 0:
        return []

    def _heuristic() -> list[str]:
        def score(item: tuple[str, str]) -> int:
            blob = (item[1] + " " + item[0]).lower()
            return -(
                any(k in blob for k in ("контакт", "contact", "о компан", "about", "магазин",
                                        "магазин", "catalog", "каталог", "продукц", "product",
                                        "филиал", "адрес", "склад"))
            )

        return [u for u, _ in sorted(links, key=score)[:max_links]]

    listing = "\n".join(f"- {u}" + (f" ({t})" if t else "") for u, t in links)
    try:
        result = await (client or llm).chat_json(
            "classifier",  # cheap task model is enough for ranking
            _LINK_RANK_SYSTEM,
            f"Candidates (max {max_links} to pick):\n{listing}",
            max_tokens=300,
            strict=True,
        )
        if result.ok and isinstance(result.data.get("urls"), list):
            allowed = {u for u, _ in links}
            picked = [u for u in result.data["urls"] if isinstance(u, str) and u in allowed]
            if picked:
                return picked[:max_links]
    except LLMError as e:
        logger.warning("deep-enrich: link ranking failed (%s); heuristic fallback", e)
    return _heuristic()


async def bump_counters(updates: dict[str, int]) -> None:
    """Upsert-increment named app_counters rows (own session: stats must not
    roll back with the work transaction)."""
    if not updates:
        return
    try:
        async with _counter_session_factory() as db:
            for key, delta in updates.items():
                if not delta:
                    continue
                stmt = (
                    pg_insert(AppCounter)
                    .values(key=key, value=delta)
                    .on_conflict_do_update(
                        index_elements=[AppCounter.key],
                        set_={"value": AppCounter.value + delta, "updated_at": func.now()},
                    )
                )
                await db.execute(stmt)
            await db.commit()
    except Exception as e:
        logger.warning("deep-enrich: counter update failed: %s", e)


async def get_counter(key: str) -> int:
    async with _counter_session_factory() as db:
        row = await db.get(AppCounter, key)
        return int(row.value) if row else 0


def _seed_urls(supplier: Supplier) -> list[str]:
    """website + source_url seeds; both normalized to http(s) with a scheme."""
    urls: list[str] = []
    for raw in (supplier.website, supplier.source_url):
        if not raw:
            continue
        u = raw.strip()
        if not u.startswith(("http://", "https://")):
            u = f"https://{u}"
        if domain_of(u):
            if u not in urls:
                urls.append(u)
    return urls


def _default_path_urls(base_url: str) -> list[str]:
    """ENRICH_SECOND_HOP_PATHS on the seed's origin (standard contact pages)."""
    parts = urlsplit(base_url)
    root = f"{parts.scheme}://{parts.netloc}"
    paths = [p.strip() for p in settings.ENRICH_SECOND_HOP_PATHS.split(",") if p.strip()]
    return [root + p for p in paths]


def _diff_fields(before: dict, after: dict, contacts_before: int, contacts_after: int,
                 locations_before: int, locations_after: int) -> list[str]:
    """Names of card areas that actually changed (for stats + the agent answer)."""
    added: list[str] = []
    scalar_map = [
        ("description", "description"),
        ("region", "region"),
        ("city", "city"),
        ("moq_text", "moq_text"),
        ("delivery_terms", "delivery_terms"),
    ]
    for key, label in scalar_map:
        was_empty = before.get(key) in (None, "")
        now_full = after.get(key) not in (None, "")
        if was_empty and now_full:
            added.append(label)
    if contacts_after > contacts_before:
        added.append("contacts")
    if locations_after > locations_before:
        added.append("locations")
    cats_b = {c.get("name") for c in (before.get("categories") or []) if isinstance(c, dict)}
    cats_a = {c.get("name") for c in (after.get("categories") or []) if isinstance(c, dict)}
    if cats_a - cats_b:
        added.append("categories")
    return sorted(set(added))


async def enrich_supplier(
    db: AsyncSession,
    supplier: Supplier,
    fields: list[str] | None = None,
    *,
    user_id: uuid.UUID | None = None,
    client=None,
    depth: int | None = None,
    max_pages: int | None = None,
) -> dict[str, Any]:
    """Run the deep enrich for one supplier. Returns the tool result dict.

    `fields` filters what the caller cares about (contacts/locations/
    categories) — the crawl targets them, but anything useful found is kept
    (R13 decision: nothing found is thrown away for not matching the query).
    """
    from app.db.models import SupplierCardHistory, SupplierContact, SupplierLocation
    from app.services.supplier_card import card_snapshot
    from app.workers.pipeline import upsert_supplier_from_extraction

    fields = [f for f in (fields or ["contacts", "locations", "categories"]) if f in
              {"contacts", "locations", "categories"}] or ["contacts", "locations", "categories"]
    depth = clamp_depth(depth)
    max_pages = max(1, min(int(max_pages or settings.DEEP_ENRICH_MAX_PAGES), 30))
    seeds = _seed_urls(supplier)
    if not seeds:
        return {"supplier_id": str(supplier.id), "updated": False,
                "error": "no website or source_url to crawl"}

    stats: dict[str, int] = {"pages_fetched": 0, "llm_links_followed": 0, "fields_added": 0}

    async def fetch_many(urls: list[str]) -> list[tuple[str, str]]:
        urls = urls[: max(0, max_pages - stats["pages_fetched"])]
        if not urls:
            return []
        pages = await fetch_pages(urls)
        stats["pages_fetched"] += len(pages)
        return pages

    # ---- round 0: homepage + seeds + default contact paths --------------
    homepage = seeds[0]
    fetched: dict[str, str] = {}
    try:
        entry_doc = await _http.fetch(homepage)
        if entry_doc.status == 200 and len(entry_doc.html) >= 1000:
            fetched[homepage] = entry_doc.html
            stats["pages_fetched"] += 1
    except Exception as e:
        logger.info("deep-enrich: homepage fetch failed url=%s err=%s", homepage, e)

    level_urls = list(seeds[1:])
    if "contacts" in fields:
        level_urls += _default_path_urls(homepage)
    for url, html in await fetch_many([u for u in dict.fromkeys(level_urls) if u not in fetched]):
        fetched[url] = html

    # ---- LLM link discovery, one round per depth level -------------------
    # depth=1: follow the best links found on the seed/default pages once;
    # depth=2: repeat from the newly fetched pages (no recursion past depth).
    for _level in range(depth):
        if stats["pages_fetched"] >= max_pages or not fetched:
            break
        candidates: list[tuple[str, str]] = []
        for url, html in list(fetched.items())[:5]:
            for u, t in same_domain_links(html, url):
                if u not in fetched:
                    candidates.append((u, t))
        if not candidates:
            break
        picked = await rank_links_llm(candidates, client=client)
        picked = [u for u in picked if u not in fetched][: max(0, max_pages - stats["pages_fetched"])]
        if not picked:
            break
        stats["llm_links_followed"] += len(picked)
        for url, html in await fetch_many(picked):
            fetched[url] = html

    await bump_counters({"deep_enrich_runs": 1})

    if not fetched:
        return {"supplier_id": str(supplier.id), "updated": False,
                "error": "no pages fetched (site unreachable?)",
                "pages_fetched": stats["pages_fetched"], "stats": stats}

    # ---- extraction + merge into the TARGET card ------------------------
    before_snap = await card_snapshot(db, supplier)

    async def _contact_count() -> int:
        rows = await db.execute(
            select(SupplierContact).where(SupplierContact.supplier_id == supplier.id)
        )
        return len(rows.scalars().all())

    async def _location_count() -> int:
        rows = await db.execute(
            select(SupplierLocation).where(SupplierLocation.supplier_id == supplier.id)
        )
        return len(rows.scalars().all())

    contacts_before = await _contact_count()
    locations_before = await _location_count()

    extractions = await batch_extract_pages(list(fetched.items()), client=client)

    updated_any = False
    for rec in extractions:
        url = rec.pop("source_url", None) or homepage
        # anchor the R1 dedup to the target: the card's known-good website and
        # exact id-anchoring fields make upsert_supplier_from_extraction land
        # on THIS row even when a deep page spells the brand differently.
        rec["website"] = supplier.website or rec.get("website")
        try:
            merged = await upsert_supplier_from_extraction(db, rec, source_url=url)
            if merged.id == supplier.id:
                updated_any = True
            else:
                logger.warning(
                    "deep-enrich: extraction landed on supplier=%s not target=%s (url=%s)",
                    merged.id, supplier.id, url,
                )
        except Exception as e:
            logger.warning("deep-enrich: extraction merge failed url=%s err=%s", url, e)
    await db.flush()
    await db.refresh(supplier)

    contacts_after = await _contact_count()
    locations_after = await _location_count()
    after_snap = await card_snapshot(db, supplier)
    fields_added = _diff_fields(
        before_snap, after_snap, contacts_before, contacts_after,
        locations_before, locations_after,
    )
    stats["fields_added"] = len(fields_added)
    unmapped = sorted(set((supplier.meta or {}).get("unmapped_categories") or []))

    # ---- ONE history row with deep-enrich provenance (R13) --------------
    if updated_any:
        db.add(SupplierCardHistory(
            supplier_id=supplier.id,
            action="update",
            source="deep_enrich",
            initiator="agent",
            snapshot_before=before_snap,
            snapshot_after=after_snap,
            changed_by=user_id,
        ))
        await db.flush()

    await bump_counters({
        "deep_enrich_pages_fetched": stats["pages_fetched"],
        "deep_enrich_fields_added": stats["fields_added"],
        "deep_enrich_llm_links_followed": stats["llm_links_followed"],
        "deep_enrich_success": 1 if updated_any else 0,
    })

    logger.info(
        "deep-enrich: supplier=%s updated=%s fields=%s pages=%d llm_links=%d depth=%d max_pages=%d",
        supplier.id, updated_any, fields_added, stats["pages_fetched"],
        stats["llm_links_followed"], depth, max_pages,
    )
    return {
        "supplier_id": str(supplier.id),
        "updated": updated_any,
        "fields_added": fields_added,
        "pages_fetched": stats["pages_fetched"],
        "llm_links_followed": stats["llm_links_followed"],
        "depth": depth,
        "max_pages": max_pages,
        "unmapped_categories": unmapped,
        "stats": stats,
    }


async def auto_deep_enrich(
    db: AsyncSession,
    supplier: Supplier,
    *,
    user_id: uuid.UUID | None = None,
    client=None,
) -> dict[str, Any]:
    """AGENT_DEEP_ENRICH_AUTO path: ONE bounded run (depth 1, 5 pages) for a
    top supplier with empty contacts. Same pipeline, tighter bounds; the
    cooldowns still apply so repeated asks cannot hammer one domain."""
    return await enrich_supplier(
        db, supplier,
        fields=["contacts", "locations", "categories"],
        user_id=user_id, client=client,
        depth=1, max_pages=5,
    )
