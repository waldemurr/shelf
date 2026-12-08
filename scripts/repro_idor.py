"""Repro for Q-005 (IDOR): user B must NOT be able to read user A's discovery run.

Usage: (docker compose up -d postgres redis) && \\
  POSTGRES_HOST=localhost REDIS_URL=redis://localhost:6379/0 \\
  uv run python scripts/repro_idor.py
Exits 0 iff GET /discover/{run_id} as user B returns 404 for A's run.
"""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient

from app.db.models import Base
from app.db.session import engine
from app.main import app

BASE = "http://test"


async def _register(client: AsyncClient, email: str) -> dict:
    r = await client.post("/auth/register", json={"email": email, "password": "secret123"})
    assert r.status_code == 201, r.text
    return r.json()


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url=BASE) as client:
        user_a = await _register(client, f"a-{id(object())}@repro.test")
        user_b = await _register(client, f"b-{id(object())}@repro.test")

        r = await client.post(
            "/discover",
            json={"query": "flour supplier"},
            headers={"Authorization": f"Bearer {user_a['access_token']}"},
        )
        assert r.status_code == 200, r.text
        run_id = r.json()["run_id"]

        r = await client.get(
            f"/discover/{run_id}",
            headers={"Authorization": f"Bearer {user_b['access_token']}"},
        )
        assert r.status_code == 404, (
            f"expected 404 for other user's run, got {r.status_code}: {r.text}"
        )
        print("OK: GET /discover/{run_id} as user B returns 404 for user A's run")


if __name__ == "__main__":
    asyncio.run(main())
