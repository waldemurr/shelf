"""R9: manager supplier-card editing — PATCH with history, revert, dedup-409,
merge reassignment, nested contact/location CRUD, role enforcement."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.routers import supplier_admin as sa
from app.db.models import (
    Supplier,
    SupplierCardHistory,
    SupplierContact,
    SupplierLocation,
    SupplierOffer,
    User,
)


async def _user(db_session, role: str = "manager") -> User:
    u = User(email=f"card-{role}-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x", role=role)
    db_session.add(u)
    await db_session.flush()
    return u


async def _supplier(db_session, **kw) -> Supplier:
    s = Supplier(
        name=kw.get("name", "ООО «ТестОпт»"),
        normalized_name=(kw.get("name", "ООО «ТестОпт»").lower()),
        website=kw.get("website"),
        region=kw.get("region", "Гомельская область"),
        city=kw.get("city", "Гомель"),
        description=kw.get("description"),
    )
    db_session.add(s)
    await db_session.flush()
    return s


async def _history(db_session, supplier_id) -> list[SupplierCardHistory]:
    return (
        (
            await db_session.execute(
                select(SupplierCardHistory)
                .where(SupplierCardHistory.supplier_id == supplier_id)
                .order_by(SupplierCardHistory.seq)
            )
        )
        .scalars()
        .all()
    )


# ---- PATCH + history -----------------------------------------------------------


async def test_manager_patches_scalars_and_history_recorded(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)
    out = await sa.patch_supplier(
        s.id,
        sa.CardPatch(region="Витебская область", city="Орша"),
        db_session,
        m,
    )
    assert out["region"] == "Витебская область" and out["city"] == "Орша"
    assert out["history_id"]
    rows = await _history(db_session, s.id)
    assert len(rows) == 1 and rows[0].action == "update"
    assert rows[0].changed_by == m.id
    assert rows[0].snapshot_before["fields"]["region"] == "Гомельская область"
    assert rows[0].snapshot_after["fields"]["region"] == "Витебская область"
    assert rows[0].snapshot_after["fields"]["normalized_name"] == s.normalized_name


async def test_name_patch_rederives_normalized_name(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)
    out = await sa.patch_supplier(s.id, sa.CardPatch(name="  ОптТорг  Гомель  "), db_session, m)
    assert out["name"] == "  ОптТорг  Гомель  "  # name is verbatim
    assert out["normalized_name"] == "оптторг гомель"  # whitespace-collapsed lowercase


async def test_non_manager_gets_403():
    """The dependency (not the route fn) is the gate, as in R3 offers: a buyer
    passed through require_manager raises 403; a manager passes."""
    from app.api.deps import require_manager

    class _Buyer:
        role = "buyer"

    class _Manager:
        role = "manager"

    with pytest.raises(HTTPException) as e:
        await require_manager(_Buyer())
    assert e.value.status_code == 403
    assert (await require_manager(_Manager())).role == "manager"


async def test_categories_replace_via_names_or_ids(db_session):
    from app.scripts.seed import load_categories

    m = await _user(db_session)
    s = await _supplier(db_session)
    await load_categories(db_session)
    out = await sa.patch_supplier(
        s.id, sa.CardPatch(category_ids=["Confectionery", "Молочные продукты"]), db_session, m
    )
    assert out["history_id"]
    from sqlalchemy import func

    from app.db.models import Category, SupplierCategory

    n = (
        await db_session.execute(
            select(func.count())
            .select_from(SupplierCategory)
            .where(SupplierCategory.supplier_id == s.id)
        )
    ).scalar_one()
    assert n == 2
    names = (
        (
            await db_session.execute(
                select(Category.name_en).join(
                    SupplierCategory, SupplierCategory.category_id == Category.id
                )
            )
        )
        .scalars()
        .all()
    )
    assert set(names) == {"Confectionery", "Dairy"}


# ---- revert --------------------------------------------------------------------


async def test_revert_restores_prior_snapshot_and_appends(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session, name="Старое имя")
    await sa.patch_supplier(
        s.id, sa.CardPatch(name="Новое имя", region="Минская область"), db_session, m
    )
    rows = await _history(db_session, s.id)
    assert len(rows) == 1
    out = await sa.revert_supplier(s.id, sa.RevertIn(history_id=rows[0].id), db_session, m)
    assert out["name"] == "Старое имя"
    assert out["region"] == "Гомельская область"  # from the pre-update snapshot
    rows = await _history(db_session, s.id)
    assert [r.action for r in rows] == ["update", "revert"]
    assert rows[1].snapshot_before["fields"]["name"] == "Новое имя"

    # a foreign history id is rejected
    with pytest.raises(HTTPException) as e:
        await sa.revert_supplier(s.id, sa.RevertIn(history_id=uuid.uuid4()), db_session, m)
    assert e.value.status_code == 422


async def test_revert_restores_contacts_and_locations(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)
    await sa.add_contact(
        s.id,
        sa.ContactIn(type="phone", value="+375 29 000-00-00", person_name="Ирина"),
        db_session,
        m,
    )
    rows = await _history(db_session, s.id)
    await sa.revert_supplier(s.id, sa.RevertIn(history_id=rows[0].id), db_session, m)
    left_q = await db_session.execute(
        select(SupplierContact).where(SupplierContact.supplier_id == s.id)
    )
    left = left_q.scalars().all()
    assert left == []  # the contact existed only after the reverted change


# ---- dedup 409 + merge ---------------------------------------------------------


async def test_website_collision_409_with_conflicting_id(db_session):
    m = await _user(db_session)
    a = await _supplier(db_session, name="Компания А", website="https://opta.by/")
    await _supplier(db_session, name="Компания Б", website="https://opta.by/")
    with pytest.raises(HTTPException) as e:
        await sa.patch_supplier(
            a.id, sa.CardPatch(website="https://opta.by/"), db_session, m
        )
    assert e.value.status_code == 409
    assert e.value.detail["conflict"] == "website"
    assert e.value.detail["conflicting_supplier_id"]


async def test_name_collision_409(db_session):
    m = await _user(db_session)
    a = await _supplier(db_session, name="Сахарторг")
    await _supplier(db_session, name="Другая")
    with pytest.raises(HTTPException) as e:
        await sa.patch_supplier(a.id, sa.CardPatch(name="другая"), db_session, m)
    assert e.value.status_code == 409 and e.value.detail["conflict"] == "normalized_name"


async def test_merge_with_true_reassigns_children_and_writes_history_on_both(db_session):
    m = await _user(db_session)
    keep = await _supplier(db_session, name="ОптА", website=None)
    dup = await _supplier(db_session, name="ОптА (дубль)", website="https://opta.by/")
    dup_contact = SupplierContact(supplier_id=dup.id, type="phone", value="+375 29 111")
    keep_contact = SupplierContact(supplier_id=keep.id, type="phone", value="+375 29 000")
    offer = SupplierOffer(supplier_id=dup.id, source="manual_call")
    loc = SupplierLocation(supplier_id=dup.id, kind="branch", city="Бобруйск")
    db_session.add_all([dup_contact, keep_contact, offer, loc])
    await db_session.flush()

    out = await sa.patch_supplier(
        keep.id,
        sa.CardPatch(website="https://opta.by/", merge=True),
        db_session,
        m,
    )
    assert out["merged_duplicate_id"] == str(dup.id)

    # children reassigned to `keep`
    assert (await db_session.get(SupplierContact, dup_contact.id)).supplier_id == keep.id
    assert (await db_session.get(SupplierLocation, loc.id)).supplier_id == keep.id
    assert (await db_session.get(SupplierOffer, offer.id)).supplier_id == keep.id
    # duplicate row is gone
    assert await db_session.get(Supplier, dup.id) is None
    # history on BOTH cards
    dup_hist = await _history(db_session, dup.id)
    assert dup_hist and dup_hist[-1].action == "merge"
    assert dup_hist[-1].snapshot_after == {"merged_into": str(keep.id)}
    keep_hist = await _history(db_session, keep.id)
    assert keep_hist and keep_hist[-1].action == "merge"
    # the shared-value contact (same type+value) was dropped during merge
    keep_contacts = (
        (
            await db_session.execute(
                select(SupplierContact).where(SupplierContact.supplier_id == keep.id)
            )
        )
        .scalars()
        .all()
    )
    values = {(c.type, c.value) for c in keep_contacts}
    assert ("phone", "+375 29 111") in values and ("phone", "+375 29 000") in values


# ---- nested contacts / locations ------------------------------------------------


async def test_contact_crud_nested(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)
    c = await sa.add_contact(
        s.id,
        sa.ContactIn(
            type="email",
            value="sales@opta.by",
            person_name="Ирина",
            role="продажи",
            department="отдел продаж",
            is_primary=True,
            source_url="https://opta.by/contacts",
        ),
        db_session,
        m,
    )
    assert c["role"] == "продажи"
    rows = await _history(db_session, s.id)
    assert rows[-1].action == "update"
    # before-snapshot was taken BEFORE the insert: contact lists differ
    assert rows[-1].snapshot_before["contacts"] == []
    assert rows[-1].snapshot_after["contacts"][0]["value"] == "sales@opta.by"

    await sa.patch_contact(
        s.id, uuid.UUID(c["id"]), sa.ContactPatch(role="руководитель продаж"), db_session, m
    )
    row = await db_session.get(SupplierContact, uuid.UUID(c["id"]))
    assert row.role == "руководитель продаж"

    # second contact + primary switch
    c2 = await sa.add_contact(
        s.id, sa.ContactIn(type="phone", value="+375 29 222-33-44"), db_session, m
    )
    await sa.patch_contact(
        s.id, uuid.UUID(c2["id"]), sa.ContactPatch(is_primary=True), db_session, m
    )
    first = await db_session.get(SupplierContact, uuid.UUID(c["id"]))
    assert first.is_primary is False  # single primary invariant

    ok = await sa.delete_contact(s.id, uuid.UUID(c["id"]), db_session, m)
    assert ok["ok"] is True
    assert await db_session.get(SupplierContact, uuid.UUID(c["id"])) is None


async def test_location_crud_nested_and_primary_mirrors(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)  # HQ Гомель
    loc = await sa.add_location(
        s.id,
        sa.LocationIn(kind="branch", region="Витебская область", city="Орша", is_primary=True),
        db_session,
        m,
    )
    row = await db_session.get(SupplierLocation, uuid.UUID(loc["id"]))
    assert row.city == "Орша"
    # primary location mirrors onto the card (R1 invariant)
    assert s.region == "Витебская область" and s.city == "Орша"

    await sa.patch_location(
        s.id, uuid.UUID(loc["id"]), sa.LocationPatch(address="ул. Ленина, 1"), db_session, m
    )
    assert (
        await db_session.get(SupplierLocation, uuid.UUID(loc["id"]))
    ).address == "ул. Ленина, 1"

    ok = await sa.delete_location(s.id, uuid.UUID(loc["id"]), db_session, m)
    assert ok["ok"] is True
    assert await db_session.get(SupplierLocation, uuid.UUID(loc["id"])) is None


async def test_history_endpoint_public_and_ordered(db_session):
    m = await _user(db_session)
    s = await _supplier(db_session)
    await sa.patch_supplier(s.id, sa.CardPatch(city="Минск"), db_session, m)
    await sa.patch_supplier(s.id, sa.CardPatch(region="Минская область"), db_session, m)
    hist = await sa.supplier_history(s.id, db_session)
    assert [h["action"] for h in hist] == ["update", "update"]  # newest first
    assert hist[0]["seq"] > hist[1]["seq"]
    assert hist[0]["changed_by"] == str(m.id)
