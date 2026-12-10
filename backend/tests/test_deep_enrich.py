"""R13: targeted deep enrich — the acceptance spine of the tool:

- default paths dead-end but an LLM-ranked same-domain link yields contacts;
- the history row carries source="deep_enrich", initiator="agent";
- depth is server-clamped to 2; the tool refuses without confirmation;
- rate limits raise DeepEnrichRateLimited (router maps to 429);
- new categories are kept (matched + meta.unmapped_categories);
- counters (app_counters) are bumped.

The web and the LLM are fakes at the module boundaries deep_enrich owns
(_http, fetch_pages, batch_extract_pages stays REAL with a fake LLM client).
"""
from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from app.ai.agent import DeepEnrichRateLimited, _deep_enrich_cooldown_remaining, _exec_tool
from app.core.config import settings
from app.db.models import AppCounter, Supplier, SupplierCardHistory, SupplierContact
from app.db.session import get_db
from app.main import app
from app.services import deep_enrich as de_mod
from app.services.deep_enrich import clamp_depth, enrich_supplier
from app.ai.client import JSONResult

HTML_HOME = """<html><head><title>ООО «ТестТорг»</title></head><body>
<h1>ООО «ТестТорг»</h1><p>Оптовая торговля продуктами питания. Работаем с 2008 года.
Отгрузка со склада в Минске, доставка по Беларуси и в Москву.</p>
<a href="/o-kompanii">О компании</a>
<a href="/kontakty-zavod">Контакты завода</a>
<a href="/assets/logo.png">logo</a>
""" + "x" * 1200 + "</body></html>"

HTML_CONTACTS = """<html><head><title>Контакты</title></head><body>
<h1>Контакты завода</h1><p>Телефон отдела продаж: +375 17 200-10-10, Иван Иванович.
Email: sales@testtorg.by. Адрес: г. Минск, ул. Складская 1.</p>
""" + "y" * 1200 + "</body></html>"

EXTRACTION_CONTACTS = {
    "name": "ООО «ТестТорг»",
    "description": "Оптовая торговля продуктами питания",
    "website": "https://testtorg.by",
    "region": "Минская область",
    "city": "Минск",
    "contacts": [
        {"type": "phone", "value": "+375 17 200-10-10", "person_name": "Иван Иванович",
         "role": "продажи", "department": None},
        {"type": "email", "value": "sales@testtorg.by", "person_name": None,
         "role": None, "department": None},
    ],
    "locations": [{"city": "Минск", "region": "Минская область", "kind": "warehouse",
                   "address": "ул. Складская 1"}],
    "categories": ["карамель", "абракадабра-несуществующая"],
    "price_value": None, "price_currency": None, "price_unit": None,
    "moq_text": None, "certificates": [], "delivery_terms": None,
    "partial": True, "is_supplier_page": True, "confidence": 0.9,
}


class FakeLLM:
    """chat_json answers link ranking with the contacts page; extraction calls
    flow through the REAL batch_extract_pages using this client (both the
    batch shape `{"pages": [...]}` and the single-page object shape)."""

    def __init__(self, ranked: list[str]):
        self.ranked = ranked

    async def chat_json(self, task, system, user, *, schema=None, max_tokens=1024,
                        strict=False, history=None):
        if "Candidates (max" in user:
            return JSONResult(ok=True, data={"urls": list(self.ranked)})
        if "kontakty-zavod" in user:
            if "===PAGE" in user:  # batch extraction
                return JSONResult(ok=True, data={
                    "pages": [{**EXTRACTION_CONTACTS, "url": "https://testtorg.by/kontakty-zavod"}]
                })
            return JSONResult(ok=True, data=dict(EXTRACTION_CONTACTS))  # single-page
        return JSONResult(ok=False, data={}, error="no data")


@pytest.fixture()
def fake_web(monkeypatch):
    """URL map: homepage + LLM-ranked contacts page answer 200; the standard
    ENRICH_SECOND_HOP_PATHS all 404 — that is the 'default paths dead-end'
    acceptance scenario."""
    paths = [p.strip() for p in settings.ENRICH_SECOND_HOP_PATHS.split(",") if p.strip()]
    pages = {"https://testtorg.by": (200, HTML_HOME),
             "https://testtorg.by/kontakty-zavod": (200, HTML_CONTACTS)}
    for p in paths:
        pages[f"https://testtorg.by{p}"] = (404, "")

    class FakeDoc:
        def __init__(self, status, html):
            self.status, self.html = status, html

    async def fake_fetch(url):
        status, html = pages.get(url, (404, ""))
        return FakeDoc(status, html)

    async def fake_fetch_pages(urls, *, stats=None):
        out = []
        for u in urls[: settings.CRAWL_MAX_PAGES_PER_DOMAIN]:
            status, html = pages.get(u, (404, ""))
            if status == 200 and len(html) >= 1000:
                out.append((u, html))
        if stats is not None:
            stats["crawl_pages_fetched"] = stats.get("crawl_pages_fetched", 0) + len(out)
        return out

    monkeypatch.setattr(de_mod, "_http", type("F", (), {"fetch": staticmethod(fake_fetch)})())
    monkeypatch.setattr(de_mod, "fetch_pages", fake_fetch_pages)
    return pages


@pytest.fixture(autouse=True)
def counters_to_scratch_db(db_session, monkeypatch):
    """bump_counters commits through its own session factory; point it at the
    scratch database for every test in this module."""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    monkeypatch.setattr(
        de_mod, "_counter_session_factory",
        async_sessionmaker(db_session.bind, expire_on_commit=False),
    )


@pytest.fixture()
def db(db_session):
    async def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        yield db_session
    finally:
        app.dependency_overrides.pop(get_db, None)


async def _make_supplier(db) -> Supplier:
    s = Supplier(name="ООО «ТестТорг»", website="https://testtorg.by",
                 source_url="https://testtorg.by", description=None)
    db.add(s)
    await db.commit()
    await db.refresh(s)
    return s


async def test_depth_clamped_to_two(monkeypatch):
    # knob is the ceiling: default knob=1 keeps even requested depth=5 at 1
    assert clamp_depth(5) == max(1, settings.DEEP_ENRICH_MAX_DEPTH)
    assert clamp_depth(0) == 1
    # with the knob raised (admin panel), the ABSOLUTE cap is 2
    monkeypatch.setattr(settings, "DEEP_ENRICH_MAX_DEPTH", 2)
    assert clamp_depth(5) == 2
    assert clamp_depth(None) == 2
    monkeypatch.setattr(settings, "DEEP_ENRICH_MAX_DEPTH", 4)
    assert clamp_depth(None) == 2  # never past the hard cap, even at knob=4


async def test_tool_refuses_without_confirmation(db, fake_web):
    s = await _make_supplier(db)
    result = await _exec_tool(db, "enrich_supplier",
                              {"supplier_id": str(s.id), "fields": ["contacts"]},
                              confirm_discovery=False, user_id=None)
    assert result.get("refused")


async def test_default_paths_dead_end_but_llm_link_yields_contacts(db, fake_web, monkeypatch):
    """THE R13 acceptance: standard paths 404; the LLM ranks /kontakty-zavod
    from the homepage's links; the card gains contacts + locations + category."""
    s = await _make_supplier(db)
    # the counters must not roll back with the caller's session: snapshot and
    # compare via fresh sessions inside bump_counters (own SessionLocal) —
    # for the test DB that is the same scratch database.
    from sqlalchemy import delete

    await db.execute(delete(AppCounter))
    await db.commit()

    result = await enrich_supplier(
        db, s, fields=["contacts", "locations", "categories"],
        client=FakeLLM(ranked=["https://testtorg.by/kontakty-zavod"]),
    )
    assert result["updated"] is True, result
    assert "contacts" in result["fields_added"]
    assert result["llm_links_followed"] >= 1

    contacts = (await db.execute(select(SupplierContact)
                                 .where(SupplierContact.supplier_id == s.id))).scalars().all()
    assert any(c.value == "+375 17 200-10-10" and c.role == "продажи" for c in contacts)

    # history provenance (R13)
    rows = (await db.execute(select(SupplierCardHistory)
                             .where(SupplierCardHistory.supplier_id == s.id))).scalars().all()
    assert rows and all(r.source == "deep_enrich" and r.initiator == "agent" for r in rows)

    # counters populated (the fixture factory points at the scratch DB)
    async with de_mod._counter_session_factory() as sdb:
        rows = (await sdb.execute(select(AppCounter))).scalars().all()
        keys = {r.key: r.value for r in rows}
    assert keys.get("deep_enrich_runs", 0) >= 1
    assert keys.get("deep_enrich_success", 0) >= 1


async def test_unmatched_categories_kept_on_meta(db, fake_web):
    s = await _make_supplier(db)
    await enrich_supplier(db, s, client=FakeLLM(ranked=["https://testtorg.by/kontakty-zavod"]))
    await db.refresh(s)
    unmapped = (s.meta or {}).get("unmapped_categories") or []
    assert "абракадабра-несуществующая" in unmapped


async def test_rate_limit_raises_after_mark(db, fake_web, monkeypatch):
    """After a run is marked, the second call inside the window raises
    DeepEnrichRateLimited (the router turns it into 429 retry_after_seconds)."""
    s = await _make_supplier(db)
    marks: dict[str, int] = {}

    async def fake_redis():
        class R:
            async def set(self, key, val, ex=None):
                marks[key] = ex

            async def ttl(self, key):
                return marks.get(key, -1)

        return R()

    from app.ai import agent as agent_mod

    monkeypatch.setattr(agent_mod.queue, "redis_client", fake_redis)

    # cooldowns empty -> run works
    assert await _deep_enrich_cooldown_remaining(str(s.id), None) == 0
    result = await _exec_tool(db, "enrich_supplier",
                              {"supplier_id": str(s.id), "confirmed": True},
                              confirm_discovery=False, user_id=None)
    assert result.get("updated") in (True, False)  # ran
    # the per-supplier cooldown is now live
    remaining = await _deep_enrich_cooldown_remaining(str(s.id), None)
    assert remaining == settings.DEEP_ENRICH_COOLDOWN_SECONDS
    with pytest.raises(DeepEnrichRateLimited):
        await _exec_tool(db, "enrich_supplier",
                         {"supplier_id": str(s.id), "confirmed": True},
                         confirm_discovery=False, user_id=None)


async def test_no_website_supplier_reports_error(db):
    s = Supplier(name="ООО БезСайта")
    db.add(s)
    await db.commit()
    await db.refresh(s)
    result = await enrich_supplier(db, s)
    assert result["updated"] is False
    assert "no website" in result["error"]
