"""R4: BYO LLM key — encrypted at rest, never echoed, resolver picks the right
client, budget guard, feature flag. DB-backed against the scratch test db.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet

from app.ai import resolver as r
from app.core.config import settings
from app.db.models import DiscoveryRun, User, UserLLMConfig


@pytest.fixture()
def secrets_key(monkeypatch):
    key = Fernet.generate_key().decode()
    monkeypatch.setattr(settings, "USER_SECRETS_KEY", key)
    monkeypatch.setattr(settings, "BYO_LLM_ENABLED", True)
    monkeypatch.setattr(r, "_fernet", None)  # reset the cached cipher
    return key


async def _user(db_session) -> User:
    u = User(email=f"byo-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x")
    db_session.add(u)
    await db_session.flush()
    return u


async def _config(db_session, user, *, budget=None, raw_key="sk-test-1234"):
    cfg = UserLLMConfig(
        user_id=user.id,
        provider="openai-compatible",
        base_url="http://localhost:9999/v1",
        model="user-model",
        api_key_enc=r.encrypt_key(raw_key),
        monthly_token_budget=budget,
    )
    db_session.add(cfg)
    await db_session.flush()
    return cfg


# ---- encryption -----------------------------------------------------------------


def test_encrypt_roundtrip_and_at_rest(secrets_key):
    enc = r.encrypt_key("sk-super-secret")
    assert b"sk-super-secret" not in enc  # not plaintext at rest
    assert r.decrypt_key(enc) == "sk-super-secret"


def test_feature_disabled_without_secrets_key(monkeypatch):
    monkeypatch.setattr(settings, "USER_SECRETS_KEY", "")
    monkeypatch.setattr(settings, "BYO_LLM_ENABLED", True)
    monkeypatch.setattr(r, "_fernet", None)
    with pytest.raises(r.BYODisabled):
        r.encrypt_key("x")


def test_wrong_key_raises_config_error(secrets_key, monkeypatch):
    enc = r.encrypt_key("sk-a")
    monkeypatch.setattr(settings, "USER_SECRETS_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(r, "_fernet", None)
    with pytest.raises(r.BYOConfigError):
        r.decrypt_key(enc)


# ---- resolver --------------------------------------------------------------------


async def test_resolver_picks_user_client_for_owned_run(db_session, secrets_key):
    u = await _user(db_session)
    await _config(db_session, u)
    client, cfg = await r.resolve_client(db_session, u.id, task="discovery")
    assert cfg is not None
    assert client is not None and client is not r.llm  # not the system singleton
    assert client.model == "user-model"
    assert client.base_url == "http://localhost:9999/v1"


async def test_resolver_system_client_for_scheduled_runs(db_session, secrets_key):
    client, cfg = await r.resolve_client(db_session, None, task="extraction")
    assert cfg is None and client is r.llm


async def test_budget_exceeded_fails_pipeline_but_agent_falls_back(db_session, secrets_key):
    u = await _user(db_session)
    await _config(db_session, u, budget=100)
    # attribute spend to this month via a run
    run = DiscoveryRun(
        user_id=u.id, query="мука", status="done", started_at=datetime.now(UTC) - timedelta(hours=1)
    )
    run.stats = {"llm": {"tokens_in": 150, "tokens_out": 0}}
    db_session.add(run)
    await db_session.flush()

    with pytest.raises(r.BYOBudgetExceeded):
        await r.resolve_client(db_session, u.id, task="discovery")
    # agent: falls back to the system client, config returned so a warning surfaces
    client, cfg = await r.resolve_client(db_session, u.id, task="agent")
    assert client is r.llm and cfg is not None


async def test_budget_counts_llm_and_llm_enrich(db_session, secrets_key):
    u = await _user(db_session)
    run = DiscoveryRun(user_id=u.id, query="мука", status="done", started_at=datetime.now(UTC))
    run.stats = {
        "llm": {"tokens_in": 10, "tokens_out": 5},
        "llm_enrich": {"calls": 1, "tokens_in": 20, "tokens_out": 5},
    }
    db_session.add(run)
    await db_session.flush()
    assert await r.month_tokens_used(db_session, u.id) == 40


# ---- API: key never echoed ---------------------------------------------------------


async def test_llm_config_api_never_returns_key(db_session, secrets_key, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import get_current_user
    from app.db.session import get_db
    from app.main import app

    u = await _user(db_session)
    raw = "sk-live-abcdef123456"

    async def override_db():
        yield db_session

    async def override_user():
        return u

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r1 = await c.put(
                "/account/llm-config",
                json={
                    "provider": "openai-compatible",
                    "base_url": "http://localhost:9999/v1",
                    "model": "user-model",
                    "api_key": raw,
                },
            )
            assert r1.status_code == 200, r1.text
            body = r1.json()
            assert body["key_last4"] == "3456"
            assert raw not in r1.text  # never echoed

            r2 = await c.get("/account/llm-config")
            assert r2.status_code == 200
            assert raw not in r2.text
            assert r2.json()["config"]["key_last4"] == "3456"
            assert r2.json()["month_tokens_used"] == 0

            # stored encrypted in the DB
            cfg = await r.get_config(db_session, u.id)
            assert raw.encode() not in cfg.api_key_enc
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)


async def test_llm_config_api_409_without_secrets_key(db_session, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import get_current_user
    from app.db.session import get_db
    from app.main import app

    u = await _user(db_session)
    monkeypatch.setattr(settings, "USER_SECRETS_KEY", "")
    monkeypatch.setattr(r, "_fernet", None)

    async def override_db():
        yield db_session

    async def override_user():
        return u

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.put(
                "/account/llm-config",
                json={
                    "base_url": "http://localhost:9999/v1",
                    "model": "m",
                    "api_key": "k",
                },
            )
            assert resp.status_code == 409
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
