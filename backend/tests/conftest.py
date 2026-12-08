"""Shared fixtures.

DB-backed tests run against a scratch postgres database (shelfsense_test) on the
compose stack's published port. When postgres is unreachable, those tests skip
so the pure-unit suite still passes on any machine.
"""

from __future__ import annotations

import os

import psycopg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.models import Base

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://shelfsense:change_me@localhost:8500/shelfsense_test",
)
ADMIN_DSN = os.environ.get(
    "TEST_ADMIN_DSN",
    "postgresql://shelfsense:change_me@localhost:8500/shelfsense",
)


def _postgres_available() -> bool:
    try:
        with psycopg.connect(ADMIN_DSN, connect_timeout=2):
            return True
    except Exception:
        return False


HAVE_POSTGRES = _postgres_available()


@pytest.fixture()
async def db_engine():
    if not HAVE_POSTGRES:
        pytest.skip("postgres not available for DB-backed tests")
    # scratch database: (re)create it from the main one if missing
    with psycopg.connect(ADMIN_DSN, autocommit=True) as admin:
        exists = admin.execute(
            "select 1 from pg_database where datname = 'shelfsense_test'"
        ).fetchone()
        if not exists:
            admin.execute("create database shelfsense_test")
    engine = create_async_engine(TEST_DB_URL)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture()
async def db_session(db_engine):
    maker = async_sessionmaker(db_engine, expire_on_commit=False)
    async with maker() as session:
        yield session
