"""R15: admin panel — access control, user lifecycle, run rerun/cancel,
backups line, runtime settings with validation + audit history.
"""
from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import DiscoveryRun, RuntimeSettingHistory, User
from app.db.session import get_db
from app.main import app
from app.services import backup as backup_mod
from app.services import email as email_svc


@pytest.fixture()
async def admin_user(db_session):
    u = User(email=f"admin-{uuid.uuid4().hex[:6]}@example.com", password_hash="x",
             role="admin", email_verified=True)
    db_session.add(u)
    await db_session.commit()
    await db_session.refresh(u)
    return u


@pytest.fixture()
async def buyer_user(db_session):
    u = User(email=f"buyer-{uuid.uuid4().hex[:6]}@example.com", password_hash="x",
             role="buyer", email_verified=True)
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


@pytest.fixture()
def as_admin(admin_user):
    _act_as(admin_user)
    yield admin_user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture()
def as_buyer(buyer_user):
    _act_as(buyer_user)
    yield buyer_user
    app.dependency_overrides.pop(get_current_user, None)


async def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


ADMIN_ENDPOINTS = [
    ("GET", "/admin/users"),
    ("GET", "/admin/discovery-runs"),
    ("GET", "/admin/backups/last"),
    ("GET", "/admin/settings"),
    ("GET", "/admin/settings/history"),
]


@pytest.mark.parametrize("method,path", ADMIN_ENDPOINTS)
async def test_non_admin_403_on_gets(db, as_buyer, method, path):
    async with await _client() as c:
        resp = await c.request(method, path)
    assert resp.status_code == 403
    assert resp.json()["detail"] == "admin role required"


async def test_non_admin_403_on_writes(db, as_buyer):
    async with await _client() as c:
        for method, path, json in [
            ("PATCH", "/admin/users/00000000-0000-0000-0000-000000000000", {"role": "admin"}),
            ("POST", "/admin/users/00000000-0000-0000-0000-000000000000/reset-password", {}),
            ("POST", "/admin/discovery-runs/00000000-0000-0000-0000-000000000000/rerun", {}),
            ("POST", "/admin/discovery-runs/00000000-0000-0000-0000-000000000000/cancel", {}),
            ("PATCH", "/admin/settings", {"key": "CRAWL_PAGE_BUDGET", "value": 10}),
        ]:
            resp = await c.request(method, path, json=json)
            assert resp.status_code == 403, (method, path)


async def test_admin_lists_users(db, as_admin):
    async with await _client() as c:
        resp = await c.get("/admin/users")
    assert resp.status_code == 200
    items = resp.json()["items"]
    assert any(u["role"] == "admin" for u in items)
    row = next(u for u in items if u["id"] == str(as_admin.id))
    assert row["email"] == as_admin.email
    assert row["email_verified"] is True
    assert row["is_active"] is True


async def test_role_change_and_deactivate(db, as_admin, buyer_user):
    async with await _client() as c:
        resp = await c.patch(f"/admin/users/{buyer_user.id}", json={"role": "manager"})
        assert resp.status_code == 200
        assert resp.json()["role"] == "manager"

        resp = await c.patch(f"/admin/users/{buyer_user.id}", json={"is_active": False})
        assert resp.status_code == 200
        assert resp.json()["is_active"] is False


async def test_deactivated_login_403(db_session, buyer_user, db):
    from app.api.deps import hash_password

    buyer_user.password_hash = hash_password("password")
    buyer_user.email_verified = True
    buyer_user.is_active = False
    await db_session.commit()
    async with await _client() as c:
        resp = await c.post(
            "/auth/login", data={"username": buyer_user.email, "password": "password"}
        )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "account_disabled"


async def test_admin_cannot_demote_or_deactivate_self(db, as_admin):
    async with await _client() as c:
        resp = await c.patch(f"/admin/users/{as_admin.id}", json={"is_active": False})
        assert resp.status_code == 422
        resp = await c.patch(f"/admin/users/{as_admin.id}", json={"role": "buyer"})
        assert resp.status_code == 422


async def test_reset_password_sends_email(db, as_admin, buyer_user, monkeypatch):
    sent: list[tuple[str, str]] = []

    async def fake_send(to, token):
        sent.append((to, token))
        return True

    monkeypatch.setattr(email_svc, "send_password_reset_email", fake_send)
    async with await _client() as c:
        resp = await c.post(f"/admin/users/{buyer_user.id}/reset-password", json={})
    assert resp.status_code == 202
    assert sent and sent[0][0] == buyer_user.email
    from sqlalchemy import text as _t

    row = (
        await db.execute(_t(
            "select password_reset_token is not null, password_reset_sent_at is not null "
            "from users where id = CAST(:id AS uuid)"
        ), {"id": str(buyer_user.id)})
    ).one()
    assert row == (True, True)


async def test_rerun_creates_run_attributed_to_admin(db, as_admin, monkeypatch):
    from app.queue.redis_arq import queue as _q

    enqueued: list[tuple[str, dict]] = []

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))
        return "job-id"

    monkeypatch.setattr(_q, "enqueue", fake_enqueue)
    run = DiscoveryRun(query="молоко", status="done")
    db.add(run)
    await db.commit()
    await db.refresh(run)
    async with await _client() as c:
        resp = await c.post(f"/admin/discovery-runs/{run.id}/rerun", json={})
    assert resp.status_code == 202
    new_id = resp.json()["run_id"]
    new_run = await db.get(DiscoveryRun, uuid.UUID(new_id))
    assert new_run is not None and new_run.id != run.id
    assert new_run.user_id == as_admin.id  # attributed to the admin
    assert new_run.query == run.query
    # the run was actually queued for the worker
    assert enqueued and enqueued[0][1] == {"run_id": new_id}


async def test_cancel_arms_token(db, as_admin, fake_redis=None):
    from app.workers import run_context as rc

    class FakeRedis:
        store = {}

        async def set(self, key, val, ex=None):
            FakeRedis.store[key] = val

        async def exists(self, key):
            return 1 if key in FakeRedis.store else 0

    async def client():
        return FakeRedis()

    import pytest as _pytest

    _pytest.MonkeyPatch().setattr(rc.queue, "redis_client", client)

    run = DiscoveryRun(query="молоко", status="running")
    db.add(run)
    await db.commit()
    await db.refresh(run)
    async with await _client() as c:
        resp = await c.post(f"/admin/discovery-runs/{run.id}/cancel", json={})
    assert resp.status_code == 202
    assert resp.json()["cancel_requested"] is True
    assert rc.CANCEL_KEY.format(run_id=str(run.id)) in FakeRedis.store
    # finished runs cannot be cancelled
    run.status = "done"
    await db.commit()
    async with await _client() as c:
        resp = await c.post(f"/admin/discovery-runs/{run.id}/cancel", json={})
    assert resp.status_code == 409


async def test_settings_patch_validates_range_and_writes_history(db, as_admin):
    async with await _client() as c:
        # in-range change works
        resp = await c.patch(
            "/admin/settings", json={"key": "DISCOVER_CLASSIFIER_MIN_CONFIDENCE", "value": 0.4}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["value"] == "0.4"
        assert settings.DISCOVER_CLASSIFIER_MIN_CONFIDENCE == 0.4  # live in-process

        # out of range -> 422
        resp = await c.patch(
            "/admin/settings", json={"key": "DISCOVER_CLASSIFIER_MIN_CONFIDENCE", "value": 7}
        )
        assert resp.status_code == 422

        # unknown key -> 422
        resp = await c.patch("/admin/settings", json={"key": "NOT_A_KEY", "value": 1})
        assert resp.status_code == 422

        # DEEP_ENRICH_MAX_DEPTH hard cap enforced by the whitelist range
        resp = await c.patch("/admin/settings", json={"key": "DEEP_ENRICH_MAX_DEPTH", "value": 3})
        assert resp.status_code == 422

    rows = (
        await db.execute(
            select(RuntimeSettingHistory)
            .where(RuntimeSettingHistory.key == "DISCOVER_CLASSIFIER_MIN_CONFIDENCE")
        )
    ).scalars().all()
    assert rows and rows[-1].new_value == "0.4" and rows[-1].old_value is None


async def test_settings_patch_bool_and_string(db, as_admin):
    async with await _client() as c:
        resp = await c.patch("/admin/settings", json={"key": "AGENT_DEEP_ENRICH_AUTO", "value": True})
        assert resp.status_code == 200
        assert settings.AGENT_DEEP_ENRICH_AUTO is True

        resp = await c.patch(
            "/admin/settings", json={"key": "ENRICH_SECOND_HOP_PATHS", "value": "/contacts,/about"}
        )
        assert resp.status_code == 200
        assert settings.ENRICH_SECOND_HOP_PATHS == "/contacts,/about"


async def test_backups_last_reads_fixture_dir(db, as_admin, monkeypatch, tmp_path):
    from pathlib import Path as _Path

    newest = tmp_path / "shelfsense-20261210-030000.dump"
    newest.write_bytes(b"x" * 100)
    (tmp_path / "shelfsense-20261210-030000.dump.sha256").write_text("abc")
    older = tmp_path / "shelfsense-20261209-030000.dump"
    older.write_bytes(b"y" * 100)
    monkeypatch.setattr(backup_mod, "backup_dir", lambda: tmp_path)

    async with await _client() as c:
        resp = await c.get("/admin/backups/last")
    assert resp.status_code == 200
    body = resp.json()["backup"]
    assert body["filename"] == newest.name
    assert body["status"] == "ok"

    empty = tmp_path / "none"
    empty.mkdir()
    monkeypatch.setattr(backup_mod, "backup_dir", lambda: empty)
    async with await _client() as c:
        resp = await c.get("/admin/backups/last")
    assert resp.json() == {"backup": None}
