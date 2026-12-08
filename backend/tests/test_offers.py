"""R3: manual offers — manager-only writes, append-only history, revert,
server-side freshness. DB-backed against the scratch test database.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.db.models import Supplier, SupplierOffer, SupplierOfferHistory, User
from app.services.offers import (
    create_offer,
    offer_freshness,
    revert_offer,
    serialize_offer,
    update_offer,
)


async def _user(db_session, role: str) -> User:
    u = User(email=f"{role}-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x", role=role)
    db_session.add(u)
    await db_session.flush()
    return u


async def _supplier(db_session) -> Supplier:
    s = Supplier(name="ООО «ОфферТест»", normalized_name="ооо «оффертест»")
    db_session.add(s)
    await db_session.flush()
    return s


def _offer_data(supplier_id=None) -> dict:
    return {
        "supplier_id": supplier_id,
        "price_tiers": [
            {"min": 1, "max": 10, "price": 50.0, "currency": "RUB", "unit": "кг"},
            {"min": 11, "max": None, "price": 45.0, "currency": "RUB", "unit": "кг"},
        ],
        "moq_min": 1, "moq_unit": "кг",
        "capacity_value": 5000, "capacity_period": "месяц",
        "notes": "по телефону 08.12",
        "source": "manual_call",
    }


async def test_manager_creates_offer_with_history(db_session):
    mgr = await _user(db_session, "manager")
    s = await _supplier(db_session)
    offer = await create_offer(db_session, _offer_data(s.id), mgr.id)
    hist = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).all()
    assert len(hist) == 1
    assert hist[0].action == "create"
    assert hist[0].snapshot_before is None
    assert hist[0].snapshot_after["price_tiers"][0]["price"] == 50.0
    assert str(hist[0].changed_by) == str(mgr.id)
    assert offer.recorded_by == mgr.id


async def test_non_manager_role_column_rejected_at_dependency_level():
    """The dependency (not the route) is the gate: buyer -> 403.
    Verified via FastAPI dependency directly in API tests below."""

    from fastapi import HTTPException

    from app.api.deps import require_manager

    class _U:
        role = "buyer"

    try:
        await require_manager(_U())
        assert False, "buyer must not pass"
    except HTTPException as e:
        assert e.status_code == 403


async def test_update_appends_history_and_snapshot_differs(db_session):
    mgr = await _user(db_session, "manager")
    s = await _supplier(db_session)
    offer = await create_offer(db_session, _offer_data(s.id), mgr.id)
    before_rows = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).all()
    await update_offer(db_session, offer, {"capacity_value": 7000, "notes": "updated"}, mgr.id)
    after_rows = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).all()
    assert len(after_rows) == len(before_rows) + 1
    newest = after_rows[-1]
    assert newest.action == "update"
    assert newest.snapshot_before["capacity_value"] == 5000.0
    assert newest.snapshot_after["capacity_value"] == 7000.0
    # history is append-only: the create row is untouched
    assert after_rows[0].id == before_rows[0].id


async def test_revert_restores_prior_snapshot_and_appends(db_session):
    mgr = await _user(db_session, "manager")
    s = await _supplier(db_session)
    offer = await create_offer(db_session, _offer_data(s.id), mgr.id)
    await update_offer(db_session, offer, {"capacity_value": 7000}, mgr.id)
    assert offer.capacity_value == 7000
    offer, hist = await revert_offer(db_session, offer, mgr.id)
    assert offer.capacity_value == 5000  # restored from the update's before-snapshot
    assert offer.notes == "по телефону 08.12"
    rows = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).all()
    assert [r.action for r in rows] == ["create", "update", "revert"]
    assert rows[2].reverted_from_history_id == rows[1].id  # revert of the update
    assert rows[2].snapshot_after["capacity_value"] == 5000.0


async def test_revert_past_creation_soft_deletes(db_session):
    mgr = await _user(db_session, "manager")
    s = await _supplier(db_session)
    offer = await create_offer(db_session, _offer_data(s.id), mgr.id)
    # revert with history_id=create -> restore "before create" = did not exist
    create_row = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).first()
    offer, hist = await revert_offer(db_session, offer, mgr.id, history_id=create_row.id)
    assert offer.is_deleted is True
    rows = (await db_session.execute(
        SupplierOfferHistory.__table__.select().where(SupplierOfferHistory.offer_id == offer.id)
    )).all()
    assert rows[-1].action == "revert"


def test_freshness_boundaries(monkeypatch):
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(settings, "OFFER_FRESHNESS_DAYS_WARN", 30)
    monkeypatch.setattr(settings, "OFFER_FRESHNESS_DAYS_STALE", 90)
    mk = SupplierOffer(supplier_id=uuid.uuid4())
    mk.recorded_at = now - timedelta(days=30)
    assert offer_freshness(mk, now) == "green"  # exactly 30 -> not over warn
    mk.recorded_at = now - timedelta(days=31)
    assert offer_freshness(mk, now) == "yellow"
    mk.recorded_at = now - timedelta(days=90)
    assert offer_freshness(mk, now) == "yellow"  # exactly 90 -> still yellow
    mk.recorded_at = now - timedelta(days=91)
    assert offer_freshness(mk, now) == "red"
    # expired by valid_until beats a fresh recording
    mk.recorded_at = now - timedelta(days=1)
    mk.valid_until = now - timedelta(days=1)
    assert offer_freshness(mk, now) == "red"
    # no dates at all -> caution
    fresh_none = SupplierOffer(supplier_id=uuid.uuid4())
    assert offer_freshness(fresh_none, now) == "yellow"


def test_serialize_offer_exposes_freshness_and_history_link(db_session):
    s_id = uuid.uuid4()
    offer = SupplierOffer(supplier_id=s_id, recorded_at=datetime.now(UTC),
                          price_tiers=[{"min": 1, "price": 10}])
    out = serialize_offer(offer)
    assert out["freshness"] == "green"
    assert out["history"] == f"/suppliers/{s_id}/offers/{offer.id}/history"
    assert "is_deleted" not in out


async def test_offers_api_flow_with_roles(db_session):
    """Full HTTP flow: buyer 403, manager create/update/revert, public read."""
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import create_access_token, get_current_user
    from app.db.session import get_db
    from app.main import app

    mgr = await _user(db_session, "manager")
    buyer = await _user(db_session, "buyer")
    s = await _supplier(db_session)

    async def override_db():
        yield db_session

    async def override_mgr():
        return mgr

    async def override_buyer():
        return buyer

    app.dependency_overrides[get_db] = override_db
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
            # buyer cannot create
            app.dependency_overrides[get_current_user] = override_buyer
            r = await client.post(f"/suppliers/{s.id}/offers", json=_offer_data())
            assert r.status_code == 403, r.text

            # manager creates
            app.dependency_overrides[get_current_user] = override_mgr
            r = await client.post(f"/suppliers/{s.id}/offers", json=_offer_data())
            assert r.status_code == 201, r.text
            offer = r.json()
            assert offer["freshness"] == "green"
            assert len(offer["price_tiers"]) == 2

            # manager updates then reverts
            r = await client.patch(f"/suppliers/{s.id}/offers/{offer['id']}",
                                   json={"capacity_value": 7000})
            assert r.status_code == 200
            assert r.json()["capacity_value"] == 7000
            r = await client.post(f"/suppliers/{s.id}/offers/{offer['id']}/revert")
            assert r.status_code == 200
            assert r.json()["capacity_value"] == 5000

            # history (manager-only)
            r = await client.get(f"/suppliers/{s.id}/offers/{offer['id']}/history")
            assert r.status_code == 200
            actions = [h["action"] for h in r.json()["items"]]
            assert actions == ["revert", "update", "create"]

            # anonymous read is public
            app.dependency_overrides.pop(get_current_user)
            r = await client.get(f"/suppliers/{s.id}/offers")
            assert r.status_code == 200 and r.json()["total"] == 1

            # JWT carries the role claim for clients
            token = create_access_token(mgr.id, mgr.role)
            from jose import jwt as _jwt

            from app.core.config import settings as _s
            claims = _jwt.decode(token, _s.JWT_SECRET, algorithms=["HS256"])
            assert claims["role"] == "manager"
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
