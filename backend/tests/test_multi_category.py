# ruff: noqa: RUF001
"""R2: multi-category extraction, synonym mapping, unmapped tracking, stats.

DB-backed tests run against the scratch shelfsense_test database (see conftest);
when postgres is unreachable they skip so CI on a bare box stays green.
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager

from app.db.models import Category, DiscoveryRun, Source, Supplier, SupplierCategory
from app.workers.pipeline import (
    match_categories,
    record_enrich_stats,
    upsert_supplier_from_extraction,
)


async def _seed_taxonomy(db, *, with_feed: bool = True) -> None:
    db.add(
        Category(
            name_en="Grains", name_ru="Зерно", synonyms=["мука", "flour", "крупы", "крупа", "зерно"]
        )
    )
    db.add(
        Category(
            name_en="Pasta",
            name_ru="Макаронные изделия",
            synonyms=["макароны", "pasta", "вермишель"],
        )
    )
    if with_feed:
        db.add(Category(name_en="Feed", name_ru="Комбикорма", synonyms=["комбикорм", "корм"]))
    await db.commit()


def _flour_pasta_extraction() -> dict:
    """Homepage of a flour-and-pasta producer with a feed line (the R2 example)."""
    return {
        "name": "ООО «МельМакарон»",
        "description": "Оптовый поставщик муки и макарон",
        "region": "Воронеж",
        "city": "Воронеж",
        "website": None,
        "contacts": [{"type": "phone", "value": "+7 (473) 000-11-22"}],
        "categories": ["мука", "крупы", "макароны", "комбикорм"],
        "price_value": None,
        "price_currency": None,
        "price_unit": None,
        "moq_text": None,
        "certificates": [],
        "delivery_terms": None,
        "partial": True,
        "is_supplier_page": True,
        "confidence": 0.85,
    }


# ---- synonym mapping ------------------------------------------------------------


async def test_match_categories_via_names_and_synonyms(db_session):
    await _seed_taxonomy(db_session)
    matched, unmapped = await match_categories(
        db_session, ["мука", "крупы", "макароны", "комбикорм", "Мука "]
    )
    names = {c.name_en for c in matched}
    assert names == {"Grains", "Pasta", "Feed"}
    assert unmapped == []


async def test_match_categories_keeps_unmapped(db_session):
    await _seed_taxonomy(db_session, with_feed=False)
    matched, unmapped = await match_categories(db_session, ["мука", "космос"])
    assert {c.name_en for c in matched} == {"Grains"}
    assert unmapped == ["космос"]


async def test_match_categories_ё_normalization(db_session):
    await _seed_taxonomy(db_session, with_feed=False)
    # е instead of ё noqa: RUF003
    matched, unmapped = await match_categories(db_session, ["зерно"])
    assert {c.name_en for c in matched} == {"Grains"}
    assert unmapped == []


# ---- upsert: multi-category persistence ------------------------------------------


async def test_upsert_creates_rows_for_all_matched_categories(db_session):
    """Fixture homepage with multiple product lines -> >=2 supplier_categories rows."""
    await _seed_taxonomy(db_session)
    s = await upsert_supplier_from_extraction(
        db_session, _flour_pasta_extraction(), source_url="https://melmakaron.ru"
    )
    rows = (
        await db_session.execute(
            SupplierCategory.__table__.select().where(SupplierCategory.supplier_id == s.id)
        )
    ).all()
    assert len(rows) >= 2
    assert len(rows) == 3  # мука+крупы -> Grains; макароны -> Pasta; комбикорм -> Feed


async def test_upsert_partial_category_match_still_persists(db_session):
    """A supplier whose categories only partially match the query is kept —
    the point is to never have to re-search it (R2 product rule)."""
    await _seed_taxonomy(db_session)
    data = _flour_pasta_extraction()
    data["categories"] = ["мука", "макароны", "абсолютно неизвестная категория"]
    s = await upsert_supplier_from_extraction(db_session, data, source_url="https://melmakaron.ru")
    assert s.id is not None
    n = len(
        (
            await db_session.execute(
                SupplierCategory.__table__.select().where(SupplierCategory.supplier_id == s.id)
            )
        ).all()
    )
    assert n == 2
    assert s.meta is not None
    assert s.meta["unmapped_categories"] == ["абсолютно неизвестная категория"]


async def test_upsert_does_not_invent_taxonomy_rows(db_session):
    await _seed_taxonomy(db_session)
    data = _flour_pasta_extraction()
    data["categories"] = ["мука", "нечто невиданное"]
    await upsert_supplier_from_extraction(db_session, data, source_url="https://x.ru")
    cats = (await db_session.execute(Category.__table__.select())).all()
    assert {c.name_en for c in cats} == {"Grains", "Pasta", "Feed"}


async def test_recrawl_does_not_duplicate_categories(db_session):
    await _seed_taxonomy(db_session)
    data = _flour_pasta_extraction()
    s = await upsert_supplier_from_extraction(db_session, data, source_url="https://x.ru")
    await upsert_supplier_from_extraction(db_session, data, source_url="https://x.ru")
    n = len(
        (
            await db_session.execute(
                SupplierCategory.__table__.select().where(SupplierCategory.supplier_id == s.id)
            )
        ).all()
    )
    assert n == 3


# ---- stats wiring -----------------------------------------------------------------


async def test_record_enrich_stats_merges_counters_and_dicts(db_engine, db_session, monkeypatch):
    import app.db.session as dbsession_mod

    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(dbsession_mod, "SessionLocal", maker)
    run = DiscoveryRun(query="мука макароны", region=None, status="running")
    db_session.add(run)
    await db_session.commit()
    await record_enrich_stats(
        str(run.id), {"suppliers_multi_category": 1, "unmapped_categories": {"комбикорм": 1}}
    )
    await record_enrich_stats(
        str(run.id),
        {"suppliers_multi_category": 1, "unmapped_categories": {"комбикорм": 2, "прайс": 1}},
    )
    await db_session.refresh(run)
    assert run.stats["suppliers_multi_category"] == 2
    assert run.stats["unmapped_categories"] == {"комбикорм": 3, "прайс": 1}
    json.dumps(run.stats)  # JSONB-serializable


async def test_run_state_carries_r2_keys():
    from app.workers.discovery import finalize_stats, new_run_state

    state = new_run_state("мука макароны", None)
    state["suppliers_multi_category"] = 1
    state["unmapped_categories"]["комбикорм"] = 2
    stats = finalize_stats(state, started_ms=0.0, llm_usage=None)
    assert stats["suppliers_multi_category"] == 1
    assert stats["unmapped_categories"] == {"комбикорм": 2}
    json.dumps(stats)


# ---- classifier hints flow through discovery -> crawl -> enrich --------------------


class _FakeDoc:
    status = 200
    html = "<html>supplier</html>" * 20


async def test_discovery_passes_category_hints_to_crawl(db_session, monkeypatch):
    import app.workers.discovery as d

    enqueued: list[tuple[str, dict]] = []

    class _FakeQueue:
        async def enqueue(self, topic, payload):
            enqueued.append((topic, payload))
            return "job"

    async def fake_fetch_page(url, run_id, state=None):
        return _FakeDoc()

    async def fake_chat_json(task, system, user, schema=None, max_tokens=256):
        from app.ai.client import JSONResult

        return JSONResult(
            ok=True,
            mode="json_object",
            data={
                "is_supplier_page": True,
                "confidence": 0.9,
                "reason": "supplier",
                "category_hints": ["мука", "макароны", 42],  # non-str filtered out
            },
        )

    monkeypatch.setattr(d, "queue", _FakeQueue())
    monkeypatch.setattr(d, "_fetch_page", fake_fetch_page)
    monkeypatch.setattr(d.llm, "chat_json", fake_chat_json)
    await d._process_candidates(
        db_session, "run-x", ["https://melmakaron.ru"], set(), d.new_run_state("мука", None)
    )
    assert len(enqueued) == 1
    topic, payload = enqueued[0]
    assert topic == "crawl.requests"
    assert payload["category_hints"] == ["мука", "макароны"]
    src = (await db_session.execute(Source.__table__.select())).first()
    assert src is not None


async def test_enrich_unions_hints_and_counts_multi_category(db_engine, db_session, monkeypatch):
    """job_enrich end-to-end on the scratch DB: hints union into extraction,
    >=2 categories recorded in run stats."""
    import app.db.session as dbsession_mod
    import app.workers.tasks as tasks

    await _seed_taxonomy(db_session)
    run = DiscoveryRun(query="мука", region=None, status="running")
    db_session.add(run)
    await db_session.commit()

    async def fake_extract(url, html, client=None):
        data = _flour_pasta_extraction()
        data["categories"] = []  # homepage extraction found no product lines
        return data

    monkeypatch.setattr(tasks, "_extract", fake_extract)
    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "SessionLocal", maker)
    # record_enrich_stats imports SessionLocal from app.db.session at call time
    monkeypatch.setattr(dbsession_mod, "SessionLocal", maker)
    res = await tasks.job_enrich(
        {},
        {
            "url": "https://melmakaron.ru",
            "html": "<html/>" * 100,
            "run_id": str(run.id),
            "category_hints": ["мука", "макароны"],
        },
    )
    assert res == {"ok": True}
    await db_session.refresh(run)
    assert run.stats["suppliers_multi_category"] == 1
    s = (await db_session.execute(Supplier.__table__.select())).first()
    cats = (
        await db_session.execute(
            SupplierCategory.__table__.select().where(SupplierCategory.supplier_id == s.id)
        )
    ).all()
    assert len(cats) == 2  # мука -> Grains, макароны -> Pasta (from hints)


# ---- API: categories exposed, rank-not-filter --------------------------------------


@asynccontextmanager
async def _api(db_session):
    """ASGI in-process client on the test's event loop (shares the session)."""
    from httpx import ASGITransport, AsyncClient

    from app.db.session import get_db
    from app.main import app

    async def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)


async def test_card_and_detail_expose_categories(db_session):
    await _seed_taxonomy(db_session)
    s = await upsert_supplier_from_extraction(
        db_session, _flour_pasta_extraction(), source_url="https://melmakaron.ru"
    )
    async with _api(db_session) as client:
        items = (await client.get("/feed")).json()["items"]
        assert items[0]["id"] == str(s.id)
        assert {c["name_en"] for c in items[0]["categories"]} == {"Grains", "Pasta", "Feed"}
        detail = (await client.get(f"/suppliers/{s.id}")).json()
        assert {c["name_ru"] for c in detail["categories"]} == {
            "Зерно",
            "Макаронные изделия",
            "Комбикорма",
        }


async def test_category_with_query_ranks_but_does_not_filter(db_session):
    await _seed_taxonomy(db_session)
    # matching supplier: мука+макароны; non-matching: only beverages
    s_match = await upsert_supplier_from_extraction(
        db_session, _flour_pasta_extraction(), source_url="https://melmakaron.ru"
    )
    await upsert_supplier_from_extraction(
        db_session,
        {
            "name": "ООО «Напитки»",
            "description": "Оптовый поставщик соков",
            "region": "Тверь",
            "website": None,
            "contacts": [{"type": "email", "value": "hi@napitki.ru"}],
            "categories": ["соки"],
            "certificates": [],
            "partial": False,
            "is_supplier_page": True,
            "confidence": 0.9,
        },
        source_url="https://napitki.ru",
    )

    async with _api(db_session) as client:
        r = await client.get("/suppliers", params={"q": "поставщик", "category": "мука"})
        items = r.json()["items"]
        ids = [i["id"] for i in items]
        # partial match is NOT filtered out; the matching supplier ranks first
        assert len(items) == 2 and ids[0] == str(s_match.id)


async def test_category_alone_still_filters(db_session):
    await _seed_taxonomy(db_session)
    await upsert_supplier_from_extraction(
        db_session, _flour_pasta_extraction(), source_url="https://melmakaron.ru"
    )
    await upsert_supplier_from_extraction(
        db_session,
        {
            "name": "ООО «Напитки»",
            "region": "Тверь",
            "website": None,
            "contacts": [{"type": "email", "value": "hi@napitki.ru"}],
            "categories": ["соки"],
            "certificates": [],
            "partial": False,
            "is_supplier_page": True,
            "confidence": 0.9,
        },
        source_url="https://napitki.ru",
    )

    async with _api(db_session) as client:
        r = await client.get("/suppliers", params={"category": "мука"})
        items = r.json()["items"]
        assert len(items) == 1 and items[0]["name"] == "ООО «МельМакарон»"
