"""R17: buyer discovery requests — the queue replaces direct discovery.

- buyer POST /discover -> 403 (direct start is manager-only);
- buyer's agent propose_discovery creates a pending request (not a run);
- agent start_discovery refuses for buyers;
- POST /discover/requests queues + cooldown 429;
- manager/admin approve -> run created, run_id set, status started;
- reject sets the reason; manager keeps direct start.
"""
from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.ai import agent as agent_mod
from app.api.deps import get_current_user
from app.db.models import DiscoveryRequest, DiscoveryRun, User
from app.db.session import get_db
from app.main import app
from app.queue.redis_arq import queue as _arq_queue


@pytest.fixture()
async def buyer(db_session):
    u = User(email=f"buy-{uuid.uuid4().hex[:6]}@example.com", password_hash="x",
             role="buyer", email_verified=True)
    db_session.add(u)
    await db_session.commit()
    await db_session.refresh(u)
    return u


@pytest.fixture()
async def manager(db_session):
    u = User(email=f"mgr-{uuid.uuid4().hex[:6]}@example.com", password_hash="x",
             role="manager", email_verified=True)
    db_session.add(u)
    await db_session.commit()
    await db_session.refresh(u)
    return u


@pytest.fixture()
def db(db_session):
    async def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        yield db_session
    finally:
        app.dependency_overrides.pop(get_db, None)


def _act_as(user: User):
    async def _override():
        return user

    app.dependency_overrides[get_current_user] = _override
    return user


def _stop_acting():
    app.dependency_overrides.pop(get_current_user, None)


async def test_buyer_cannot_start_discovery_directly(db, buyer):
    _act_as(buyer)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.post("/discover", json={"query": "карамель Орша"})
        assert resp.status_code == 403
    finally:
        _stop_acting()


async def test_manager_keeps_direct_start(db, manager, monkeypatch):
    _act_as(manager)

    async def fake_enqueue(topic, payload):
        return "job"

    monkeypatch.setattr(_arq_queue, "enqueue", fake_enqueue)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.post("/discover", json={"query": "карамель Орша", "region": "BY"})
        assert resp.status_code in (200, 201), resp.text
        assert resp.json()["run_id"]
    finally:
        _stop_acting()


async def test_agent_propose_for_buyer_creates_request(db, buyer, db_session):
    """The agent tool: propose_discovery with user_role=buyer queues a request."""
    result = await agent_mod._exec_tool(
        db_session, "propose_discovery",
        {"query": "карамель Орша", "region": "BY", "rationale": "мало результатов"},
        confirm_discovery=False, user_id=str(buyer.id), user_role="buyer",
    )
    assert result["proposed"] is True
    assert result["queued_for_approval"] is True
    row = (
        await db_session.execute(
            select(DiscoveryRequest).where(DiscoveryRequest.id == uuid.UUID(result["request_id"]))
        )
    ).scalars().one()
    assert row.status == "pending"
    assert row.user_id == buyer.id
    # and no run was created
    runs = (
        await db_session.execute(select(DiscoveryRun).where(DiscoveryRun.user_id == buyer.id))
    ).scalars().all()
    assert runs == []


async def test_agent_start_refused_for_buyer(db_session, buyer):
    result = await agent_mod._exec_tool(
        db_session, "start_discovery",
        {"query": "карамель", "confirmed": True},
        confirm_discovery=True, user_id=str(buyer.id), user_role="buyer",
    )
    assert result["started"] is False
    assert "buyers" in result["refused"]


async def test_agent_start_allowed_for_manager(db_session, manager, monkeypatch):
    async def fake_redis():
        class R:
            store: dict = {}

            async def set(self, *a, **k):
                return True

            async def ttl(self, *a, **k):
                return 0

        return R()

    async def fake_enqueue(topic, payload):
        return "job"

    monkeypatch.setattr(agent_mod.queue, "redis_client", fake_redis)
    monkeypatch.setattr(_arq_queue, "enqueue", fake_enqueue)
    result = await agent_mod._exec_tool(
        db_session, "start_discovery",
        {"query": "карамель", "region": "BY", "confirmed": True},
        confirm_discovery=True, user_id=str(manager.id), user_role="manager",
    )
    assert result["started"] is True
    assert result["run_id"]


async def test_request_queue_and_cooldown(db, buyer, monkeypatch):
    from app.core.config import settings as s

    class FakeRedis:
        store: dict = {}

        async def set(self, key, val, ex=None):
            FakeRedis.store[key] = ex

        async def ttl(self, key):
            return FakeRedis.store.get(key, -1)

    async def client():
        return FakeRedis()

    monkeypatch.setattr(_arq_queue, "redis_client", client)
    _act_as(buyer)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            first = await c.post(
                "/discover/requests",
                json={"query": "карамель Орша", "region": "BY", "rationale": "нужно для закупки"},
            )
            assert first.status_code == 202, first.text
            assert first.json()["status"] == "pending"

            # cooldown: cooldown key armed with the configured window
            second = await c.post("/discover/requests", json={"query": "зефир"})
            assert second.status_code == 429
            retry = second.json()["detail"]["retry_after_seconds"]
            assert retry == s.DISCOVERY_REQUEST_COOLDOWN_SECONDS

            # my requests list shows the pending one
            mine = await c.get("/discover/requests/mine")
            assert mine.status_code == 200
            assert mine.json()["items"][0]["query"] == "карамель Орша"
    finally:
        _stop_acting()


async def test_approve_creates_run_and_reject_sets_reason(db, buyer, db_session, monkeypatch):
    """Reviews are admin-only (R15 access control); the run still belongs to
    the requester."""
    admin = User(email=f"adm-{uuid.uuid4().hex[:6]}@example.com", password_hash="x",
                 role="admin", email_verified=True)
    db_session.add(admin)
    await db_session.commit()
    await db_session.refresh(admin)

    req = DiscoveryRequest(user_id=buyer.id, query="карамель Орша", region="BY",
                           rationale="нужно для закупки")
    db.add(req)
    await db.commit()
    await db.refresh(req)

    async def fake_enqueue(topic, payload):
        return "job"

    monkeypatch.setattr(_arq_queue, "enqueue", fake_enqueue)

    # buyer cannot review
    _act_as(buyer)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.post(f"/admin/discovery-requests/{req.id}/approve", json={})
        assert resp.status_code == 403
    finally:
        _stop_acting()

    _act_as(admin)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            approve = await c.post(f"/admin/discovery-requests/{req.id}/approve", json={})
            assert approve.status_code == 202, approve.text
            run_id = approve.json()["run_id"]

            await db.rollback()  # drop cached state; re-read fresh
            row = (
                await db.execute(
                    select(DiscoveryRequest).where(DiscoveryRequest.id == req.id)
                )
            ).scalars().one()
            assert row.status == "started"
            assert str(row.run_id) == run_id
            assert row.reviewed_by == admin.id

            run = await db.get(DiscoveryRun, uuid.UUID(run_id))
            assert run is not None
            assert run.user_id == buyer.id  # the run belongs to the requester
            assert run.query == "карамель Орша"

            # a second request can be rejected with a reason
            req2 = DiscoveryRequest(user_id=buyer.id, query="мармелад")
            db.add(req2)
            await db.commit()
            await db.refresh(req2)
            reject = await c.post(
                f"/admin/discovery-requests/{req2.id}/reject",
                json={"reason": "не в плане закупок на квартал"},
            )
            assert reject.status_code == 200
            assert reject.json()["status"] == "rejected"

            await db.rollback()
            row2 = (
                await db.execute(
                    select(DiscoveryRequest).where(DiscoveryRequest.id == req2.id)
                )
            ).scalars().one()
            assert row2.review_note == "не в плане закупок на квартал"
    finally:
        _stop_acting()


async def test_buyer_gets_own_run_status_only(db_session, buyer, manager):
    """get_discovery_status stays read-only but scoped: a buyer cannot read
    another user's run (404-equivalent error result)."""
    run = DiscoveryRun(user_id=manager.id, query="secret", status="done")
    db_session.add(run)
    await db_session.commit()
    await db_session.refresh(run)
    result = await agent_mod._exec_tool(
        db_session, "get_discovery_status", {"run_id": str(run.id)},
        confirm_discovery=False, user_id=str(buyer.id), user_role="buyer",
    )
    assert result.get("error") == "run not found"
    own = await agent_mod._exec_tool(
        db_session, "get_discovery_status", {"run_id": str(run.id)},
        confirm_discovery=False, user_id=str(manager.id), user_role="manager",
    )
    assert own["run_id"] == str(run.id)
