"""R1: locations under one supplier card — same-brand merge, region search over
branches, no over-merge of different legal entities, HQ mirroring, stats.
"""
from __future__ import annotations

from app.db.models import DiscoveryRun, SupplierContact, SupplierLocation
from app.workers.pipeline import (
    count_supplier_locations,
    domain_of,
    upsert_supplier_from_extraction,
)


def _two_city_extraction(city: str, address: str) -> dict:
    """Same brand, same domain, different city pages."""
    return {
        "name": "ООО «АгроТрейд»" if city == "Воронеж" else "АгроТрейд — Липецк",
        "description": "Оптовые поставки продуктов",
        "region": city, "city": city, "website": "agrotrade.ru",
        "contacts": [
            {"type": "phone", "value": "+7 (473) 111-00-01", "role": "продажи", "city": city},
            {"type": "email", "value": "info@agrotrade.ru"},
        ],
        "locations": [
            {"kind": "hq", "country": "Россия", "region": "Воронежская область",
             "city": "Воронеж", "address": "ул. Кирова, 4",
             "phone": "+7 (473) 111-00-01"},
            {"kind": "branch", "country": "Россия", "region": city,
             "city": city, "address": address, "phone": "+7 (473) 222-00-02"},
        ] if city != "Воронеж" else [
            {"kind": "hq", "country": "Россия", "region": "Воронежская область",
             "city": "Воронеж", "address": "ул. Кирова, 4",
             "phone": "+7 (473) 111-00-01"},
        ],
        "categories": [], "price_value": None, "price_currency": None,
        "price_unit": None, "moq_text": None, "certificates": [],
        "delivery_terms": None, "partial": False, "is_supplier_page": True,
        "confidence": 0.9,
    }


def test_domain_of_strips_www_scheme_port():
    assert domain_of("https://www.muka.by/kontakty") == "muka.by"
    assert domain_of("muka.by:8080") == "muka.by"
    assert domain_of("http://muka.by") == "muka.by"
    assert domain_of(None) is None and domain_of("") is None


async def test_same_domain_two_cities_merge_into_one_supplier(db_session):
    """Two discovered pages of the same brand in different cities -> ONE supplier
    with TWO locations, not two suppliers."""
    s1 = await upsert_supplier_from_extraction(db_session, _two_city_extraction("Воронеж", "ул. Кирова, 4"),
                                               source_url="https://agrotrade.ru/")
    s2 = await upsert_supplier_from_extraction(db_session, _two_city_extraction("Липецк", "ул. Ленина, 10"),
                                               source_url="https://agrotrade.ru/lipetsk")
    assert s1.id == s2.id  # merged
    n = await count_supplier_locations(db_session, s1.id)
    assert n == 2
    locs = (await db_session.execute(
        SupplierLocation.__table__.select().where(SupplierLocation.supplier_id == s1.id)
    )).all()
    kinds = {l.kind for l in locs}
    assert kinds == {"hq", "branch"}
    primaries = [l for l in locs if l.is_primary]
    assert len(primaries) == 1 and primaries[0].kind == "hq"


async def test_primary_location_mirrored_onto_supplier(db_session):
    s = await upsert_supplier_from_extraction(db_session, _two_city_extraction("Липецк", "ул. Ленина, 10"),
                                              source_url="https://agrotrade.ru/lipetsk")
    # the first crawl had no locations in DB order... this run creates both rows;
    # primary is the explicit hq -> Воронеж mirrored
    assert s.region == "Воронежская область"
    assert s.city == "Воронеж"


async def test_region_search_hits_non_hq_location(db_session):
    from httpx import ASGITransport, AsyncClient

    from app.db.session import get_db
    from app.main import app

    await upsert_supplier_from_extraction(db_session, _two_city_extraction("Воронеж", "ул. Кирова, 4"),
                                          source_url="https://agrotrade.ru/")
    await upsert_supplier_from_extraction(db_session, _two_city_extraction("Липецк", "ул. Ленина, 10"),
                                          source_url="https://agrotrade.ru/lipetsk")
    # a supplier located only in Moscow — must NOT match the Липецк query
    await upsert_supplier_from_extraction(db_session, {
        "name": "ООО «МосПродукт»", "region": "Москва", "city": "Москва",
        "contacts": [{"type": "phone", "value": "+7 495 500-50-50"}],
        "locations": [{"kind": "hq", "region": "Москва", "city": "Москва"}],
        "categories": [], "certificates": [], "partial": False,
        "is_supplier_page": True, "confidence": 0.9,
    }, source_url="https://mosprodukt.ru")

    async def override():
        yield db_session

    app.dependency_overrides[get_db] = override
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            r = await client.get("/suppliers", params={"region": "Липецк"})
            items = r.json()["items"]
            assert len(items) == 1
            assert items[0]["name"].startswith("ООО «АгроТрейд»")
            assert items[0]["locations_count"] == 2  # badge data on the card
            detail = (await client.get(f"/suppliers/{items[0]['id']}")).json()
            assert len(detail["locations"]) == 2
            # a branch city matches even when the HQ region does not
            r2 = await client.get("/suppliers", params={"region": "Воронеж"})
            assert any(i["name"].startswith("ООО «АгроТрейд»") for i in r2.json()["items"])
            detail = (await client.get(f"/suppliers/{items[0]['id']}")).json()
            assert len(detail["locations"]) == 2
    finally:
        app.dependency_overrides.pop(get_db, None)


async def test_different_legal_entities_do_not_merge(db_session):
    """Same city, similar names, DIFFERENT domains -> two suppliers."""
    a = dict(_two_city_extraction("Воронеж", "ул. Кирова, 4"))
    a["website"] = "agrotrade.ru"
    b = dict(_two_city_extraction("Воронеж", "ул. Плехановая, 9"))
    b["name"] = "ООО «АгроТрейд-Опт»"  # similar brand, different legal entity
    b["website"] = "agrotrade-opt.ru"
    s1 = await upsert_supplier_from_extraction(db_session, a, source_url="https://agrotrade.ru/")
    s2 = await upsert_supplier_from_extraction(db_session, b, source_url="https://agrotrade-opt.ru/")
    assert s1.id != s2.id


async def test_contacts_attach_to_branch_location(db_session):
    """R7×R1: a contact carrying a branch city is attached to that location."""
    data = _two_city_extraction("Липецк", "ул. Ленина, 10")
    data["contacts"].append(
        {"type": "phone", "value": "+7 (473) 222-00-02", "role": "логистика",
         "city": "Липецк"},
    )
    s = await upsert_supplier_from_extraction(db_session, data, source_url="https://agrotrade.ru/lipetsk")
    locs = (await db_session.execute(
        SupplierLocation.__table__.select().where(SupplierLocation.supplier_id == s.id)
    )).all()
    by_city = {l.city: l for l in locs}
    contacts = (await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all()
    lipetsk_phone = next(c for c in contacts if c.value == "+7 (473) 222-00-02")
    assert lipetsk_phone.location_id == by_city["Липецк"].id  # branch-level
    shared = next(c for c in contacts if c.value == "info@agrotrade.ru")
    assert shared.location_id is None  # supplier-level


async def test_suppliers_with_multiple_locations_stat(db_engine, db_session, monkeypatch):
    import app.db.session as dbsession_mod
    import app.workers.tasks as tasks

    run = DiscoveryRun(query="агро трейд", region=None, status="running")
    db_session.add(run)
    await db_session.commit()

    async def fake_extract(url, html, client=None):
        return _two_city_extraction("Липецк", "ул. Ленина, 10")

    monkeypatch.setattr(tasks, "_extract", fake_extract)
    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "SessionLocal", maker)
    monkeypatch.setattr(dbsession_mod, "SessionLocal", maker)
    res = await tasks.job_enrich({}, {"url": "https://agrotrade.ru/lipetsk",
                                      "html": "<html/>" * 100, "run_id": str(run.id)})
    assert res == {"ok": True}
    await db_session.refresh(run)
    assert run.stats["suppliers_with_multiple_locations"] == 1
