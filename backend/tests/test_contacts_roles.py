"""R7: contacts are a team with roles (person, role, department, primary,
source_url, location_id). DB-backed against the scratch test database.
"""
from __future__ import annotations

from app.db.models import DiscoveryRun, Supplier, SupplierContact
from app.workers.pipeline import _mark_primary_contact, upsert_supplier_from_extraction


def _team_extraction() -> dict:
    """Homepage with a named sales manager and a logistics department."""
    return {
        "name": "ООО «ТоргСнаб»", "description": "Оптовая торговля продуктами",
        "region": "Казань", "city": "Казань", "website": None,
        "contacts": [
            {"type": "phone", "value": "+7 (843) 210-10-10",
             "person_name": "Иван Петров", "role": "продажи", "department": "Отдел продаж"},
            {"type": "email", "value": "sales@torgsnab.ru",
             "person_name": "Иван Петров", "role": "продажи", "department": None},
            {"type": "phone", "value": "+7 (843) 210-10-11",
             "person_name": None, "role": "логистика", "department": "Логистика"},
            {"type": "email", "value": "info@torgsnab.ru",
             "person_name": None, "role": None, "department": None},
        ],
        "categories": [], "price_value": None, "price_currency": None,
        "price_unit": None, "moq_text": None, "certificates": [],
        "delivery_terms": None, "partial": True, "is_supplier_page": True,
        "confidence": 0.9,
    }


async def test_named_sales_manager_gets_role_and_person(db_session):
    s = await upsert_supplier_from_extraction(db_session, _team_extraction(),
                                              source_url="https://torgsnab.ru")
    rows = (await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all()
    manager = next(r for r in rows if r.value == "+7 (843) 210-10-10")
    assert manager.role == "продажи"
    assert manager.person_name == "Иван Петров"
    assert manager.department == "Отдел продаж"
    assert manager.source_url == "https://torgsnab.ru"
    assert manager.is_primary is True  # sales line preferred as primary


async def test_role_less_contact_stays_without_role(db_session):
    s = await upsert_supplier_from_extraction(db_session, _team_extraction(),
                                              source_url="https://torgsnab.ru")
    rows = (await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all()
    plain = next(r for r in rows if r.value == "info@torgsnab.ru")
    assert plain.role is None and plain.person_name is None
    assert plain.is_primary is False


async def test_recrawl_enriches_role_without_duplicating(db_session):
    """Second crawl of the same page: no copies, and a role previously missing
    gets filled in."""
    s = await upsert_supplier_from_extraction(db_session, _team_extraction(),
                                              source_url="https://torgsnab.ru")
    partial = dict(_team_extraction())
    partial["contacts"] = [{"type": "email", "value": "info@torgsnab.ru"}]
    await upsert_supplier_from_extraction(db_session, partial, source_url="https://torgsnab.ru")
    rows = (await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all()
    assert len(rows) == 4  # no duplicates
    # the sales row kept its role (first-hop wins over a role-less re-crawl)
    manager = next(r for r in rows if r.value == "+7 (843) 210-10-10")
    assert manager.role == "продажи"


async def test_location_level_contact_persists(db_session):
    """R7×R1: contacts may attach to a location row; others stay supplier-level."""
    from app.db.models import SupplierLocation

    s = await upsert_supplier_from_extraction(db_session, _team_extraction(),
                                              source_url="https://torgsnab.ru")
    branch = SupplierLocation(supplier_id=s.id, kind="branch", city="Набережные Челны",
                              region="Татарстан")
    db_session.add(branch)
    await db_session.flush()

    data = _team_extraction()
    data["contacts"] = [data["contacts"][2]]  # the logistics phone only
    data["contacts"][0]["location_id"] = str(branch.id)
    await upsert_supplier_from_extraction(db_session, data, source_url="https://torgsnab.ru")
    rows = (await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all()
    logistics = next(r for r in rows if r.value == "+7 (843) 210-10-11")
    assert logistics.location_id == branch.id  # branch-level
    sales = next(r for r in rows if r.value == "+7 (843) 210-10-10")
    assert sales.location_id is None  # supplier-level


async def test_partial_supplier_with_named_contact_is_created(db_session):
    """The relaxed homepage rule (§5) holds with roles: name + region + a named
    contact IS a valid partial card."""
    data = dict(_team_extraction())
    data["categories"] = []
    s = await upsert_supplier_from_extraction(db_session, data, source_url="https://torgsnab.ru")
    assert s.id is not None and s.meta["partial"] is True
    n = len((await db_session.execute(
        SupplierContact.__table__.select().where(SupplierContact.supplier_id == s.id)
    )).all())
    assert n == 4


def test_primary_fallback_marks_first_contact():
    class _C:
        def __init__(self, id_, role=None, is_primary=False):
            self.id = id_
            self.role = role
            self.is_primary = is_primary

    a, b = _C("2"), _C("1", role="логистика")
    _mark_primary_contact([a, b])
    # no sales line and no explicit primary -> lowest id ("first" row) wins
    assert b.is_primary is True and a.is_primary is False

    a2, b2, c2 = _C("1"), _C("2", role="логистика"), _C("3", role="отдел продаж")
    _mark_primary_contact([a2, b2, c2])
    assert c2.is_primary is True and not a2.is_primary and not b2.is_primary  # sales wins


async def test_contacts_with_role_stat_recorded(db_engine, db_session, monkeypatch):
    """job_enrich counts role-tagged contacts into run stats."""
    import app.db.session as dbsession_mod
    import app.workers.tasks as tasks

    run = DiscoveryRun(query="поставщик продукты", region=None, status="running")
    db_session.add(run)
    await db_session.commit()

    async def fake_extract(url, html, client=None):
        return _team_extraction()

    monkeypatch.setattr(tasks, "_extract", fake_extract)
    maker = dbsession_mod.async_sessionmaker(db_engine, expire_on_commit=False)
    monkeypatch.setattr(tasks, "SessionLocal", maker)
    monkeypatch.setattr(dbsession_mod, "SessionLocal", maker)

    res = await tasks.job_enrich({}, {"url": "https://torgsnab.ru",
                                      "html": "<html/>" * 100, "run_id": str(run.id)})
    assert res == {"ok": True}
    await db_session.refresh(run)
    assert run.stats["contacts_with_role"] == 3
    s = (await db_session.execute(Supplier.__table__.select())).first()
    assert s is not None
