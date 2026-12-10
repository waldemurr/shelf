"""R16: email verification flow — register 202, verify, expired/used tokens,
unverified login, resend throttle, SMTP failure never 500s registration.

Router tests run through the real app with `get_db` overridden to the scratch
database and a fake SMTP transport (the email service is patched at the
`send_email` boundary so no network is touched).
"""
from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.core.config import settings
from app.db.models import User
from app.db.session import get_db
from app.main import app
from app.services import email as email_svc


@pytest.fixture()
def db(db_session):
    """Router dependency override -> scratch database session."""
    async def _override():
        yield db_session

    app.dependency_overrides[get_db] = _override
    try:
        yield db_session
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.fixture()
def verification_required(monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_VERIFICATION_REQUIRED", True)


async def _register(client: AsyncClient, email: str, password: str = "secret123"):
    return await client.post(
        "/auth/register",
        json={"email": email, "password": password, "locale": "ru"},
    )


async def _register_and_get_token(db, client: AsyncClient, email: str) -> str:
    """Register and recover the raw token from the DB-stored hash by trying
    the known raw token captured via the fake transport."""
    resp = await _register(client, email)
    assert resp.status_code == 202, resp.text
    return _LAST_SENT_TOKENS[email]


# ---- fake SMTP capture -------------------------------------------------

_LAST_SENT_TOKENS: dict[str, str] = {}
_LAST_SENT: list[tuple[str, str]] = []  # (to, subject)


@pytest.fixture()
def fake_smtp(monkeypatch):
    """Capture sends; record the raw token from the verification link."""
    _LAST_SENT_TOKENS.clear()
    _LAST_SENT.clear()

    async def fake_send(to: str, subject: str, text: str, html: str) -> None:
        _LAST_SENT.append((to, subject))
        # the raw token is the query value of the only link in the body
        for part in (text, html):
            if "/verify-email?token=" in part:
                _LAST_SENT_TOKENS[to] = part.split("/verify-email?token=", 1)[1].split()[0]
                break

    async def failing_send(to: str, subject: str, text: str, html: str) -> None:
        raise ConnectionRefusedError("smtp down")

    return {"fake": fake_send, "failing": failing_send}


@pytest.fixture()
def smtp_ok(monkeypatch, fake_smtp):
    monkeypatch.setattr(email_svc, "send_email", fake_smtp["fake"])
    return fake_smtp


@pytest.fixture()
def smtp_down(monkeypatch, fake_smtp):
    monkeypatch.setattr(email_svc, "send_email", fake_smtp["failing"])
    return fake_smtp


@pytest.fixture()
def local_redis(monkeypatch):
    """The resend throttle is best-effort (Redis down => allow), so tests must
    point the auth router at the compose stack's published Redis to exercise
    the real INCR/EXPIRE counter (scratch db 15, flushed after)."""
    import redis.asyncio as aioredismod

    from app.api.routers import auth as auth_mod

    r = aioredismod.Redis.from_url("redis://localhost:8501/15")

    async def fake_redis_client():
        return r

    monkeypatch.setattr(auth_mod.queue, "redis_client", fake_redis_client)
    yield r


# ---- tests ---------------------------------------------------------------


async def test_register_returns_202_without_access_token(db, smtp_ok):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await _register(c, f"reg-{uuid.uuid4().hex[:8]}@example.com")
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["verification_required"] is True
    assert "access_token" not in body


async def test_verify_email_marks_verified_and_returns_token(db, smtp_ok):
    email = f"verify-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        token = _LAST_SENT_TOKENS[email]
        resp = await c.post("/auth/verify-email", json={"token": token})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["access_token"]
    user = (
        await db.execute(select(User).where(User.email == email))
    ).scalars().one()
    assert user.email_verified is True
    assert user.email_verification_token is None  # single use


async def test_used_token_rejected(db, smtp_ok):
    email = f"used-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        token = _LAST_SENT_TOKENS[email]
        first = await c.post("/auth/verify-email", json={"token": token})
        assert first.status_code == 200
        second = await c.post("/auth/verify-email", json={"token": token})
    assert second.status_code == 400  # already consumed


async def test_invalid_token_rejected(db, smtp_ok):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.post("/auth/verify-email", json={"token": "no-such-token"})
    assert resp.status_code == 400


async def test_expired_token_rejected(db, smtp_ok, monkeypatch):
    email = f"expired-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        user = (await db.execute(select(User).where(User.email == email))).scalars().one()
        # push the send time beyond the TTL
        old = user.email_verification_sent_at.replace(
            year=user.email_verification_sent_at.year - 1
        )
        user.email_verification_sent_at = old
        await db.commit()
        resp = await c.post(
            "/auth/verify-email", json={"token": _LAST_SENT_TOKENS[email]}
        )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "token_expired"


async def test_unverified_login_403(db, smtp_ok):
    email = f"unverified-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        resp = await c.post(
            "/auth/login", data={"username": email, "password": "secret123"}
        )
    assert resp.status_code == 403
    assert resp.json()["detail"] == "email_not_verified"


async def test_verified_login_ok(db, smtp_ok):
    email = f"verified-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        await c.post("/auth/verify-email", json={"token": _LAST_SENT_TOKENS[email]})
        resp = await c.post(
            "/auth/login", data={"username": email, "password": "secret123"}
        )
    assert resp.status_code == 200, resp.text
    assert resp.json()["access_token"]


async def test_resend_rate_limited(db, smtp_ok, local_redis, monkeypatch):
    monkeypatch.setattr(settings, "EMAIL_VERIFICATION_RESEND_LIMIT", 3)
    email = f"resend-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        await _register(c, email)
        for _ in range(3):
            resp = await c.post("/auth/resend-verification", json={"email": email})
            assert resp.status_code == 202, resp.text
        fourth = await c.post("/auth/resend-verification", json={"email": email})
    assert fourth.status_code == 429
    assert fourth.json()["detail"] == "resend_rate_limited"
    # and the counter lived in real redis
    assert await local_redis.ttl(f"email:resend:{email}") > 0


async def test_smtp_failure_does_not_500(db, smtp_down):
    email = f"smtpfail-{uuid.uuid4().hex[:8]}@example.com"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await _register(c, email)
    assert resp.status_code == 202, resp.text  # registration survives
    user = (await db.execute(select(User).where(User.email == email))).scalars().one()
    assert user.email_verified is False
    assert user.email_verification_token is not None  # resend can fix it


async def test_verification_disabled_returns_token(db_session, monkeypatch):
    """EMAIL_VERIFICATION_REQUIRED=false: legacy 201 + immediate token."""
    from app.db.session import get_db as _get_db

    async def _override():
        yield db_session

    app.dependency_overrides[_get_db] = _override
    monkeypatch.setattr(settings, "EMAIL_VERIFICATION_REQUIRED", False)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await _register(c, f"legacy-{uuid.uuid4().hex[:8]}@example.com")
        assert resp.status_code == 201, resp.text
        assert resp.json()["access_token"]
    finally:
        app.dependency_overrides.pop(_get_db, None)
