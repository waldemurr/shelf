"""Regression: Postgres Numeric columns arrive as Decimal in tool results
(price_value, rating, data_completeness) and crashed the agent with

    TypeError: Object of type Decimal is not JSON serializable
      at backend/app/ai/agent.py:519 in _run_native

to_jsonable must coerce them before json.dumps / the unified contract.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from decimal import Decimal

import pytest

import app.ai.agent as agent
from app.ai.client import Capabilities, JSONResult

# ---- unit: to_jsonable ---------------------------------------------------------


def test_to_jsonable_coerces_decimal_uuid_date():
    out = agent.to_jsonable(
        {
            "price_value": Decimal("50.00"),
            "id": uuid.UUID(int=1),
            "d": date(2026, 12, 9),
            "dt": datetime(2026, 12, 9, 12, 30),
        }
    )
    assert out["price_value"] == 50.0
    assert isinstance(out["price_value"], float)
    assert out["id"] == "00000000-0000-0000-0000-000000000001"
    assert out["d"] == "2026-12-09"
    assert out["dt"] == "2026-12-09T12:30:00"
    # the original crash: a plain json.dumps must now accept the result
    json.dumps(out)


def test_to_jsonable_leaves_plain_values_untouched():
    payload = {"s": "текст", "i": 7, "f": 2.5, "b": True, "n": None, "l": [1, "a", None]}
    out = agent.to_jsonable(payload)
    assert out == payload
    assert isinstance(out["s"], str) and isinstance(out["i"], int)


def test_to_jsonable_raises_on_unknown_type():
    class Weird:
        pass

    with pytest.raises(TypeError, match="not JSON serializable"):
        agent.to_jsonable({"x": Weird()})


# ---- integration: POST /agent/ask over search_suppliers --------------------------


async def test_agent_ask_search_with_decimal_price_returns_200(db_session, monkeypatch):
    """A search_suppliers result carrying Decimal price_value must yield HTTP 200
    with a numeric price_value in the unified contract (native tool mode)."""
    from httpx import ASGITransport, AsyncClient

    from app.api.deps import get_current_user
    from app.db.models import Supplier, User
    from app.db.session import get_db
    from app.main import app

    user = User(email=f"json-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x")
    db_session.add(user)
    supplier = Supplier(
        name="Gomel Sugar Plant",
        region="BY",
        city="Gomel",
        price_value=Decimal("50.00"),  # Numeric(14,2) -> Decimal, the crash trigger
        price_currency="BYN",
        data_completeness=Decimal("0.75"),
    )
    db_session.add(supplier)
    await db_session.flush()

    async def override_db():
        yield db_session

    async def override_user():
        return user

    class FakeRedis:
        """Filter cache must not touch a real redis."""

        def __init__(self) -> None:
            self.store: dict = {}

        async def get(self, key):
            return self.store.get(key)

        async def set(self, key, value, ex=None):
            self.store[key] = value

    async def fake_redis():
        return FakeRedis()

    monkeypatch.setattr(agent.queue, "redis_client", fake_redis)

    # scripted LLM: capabilities -> search_suppliers tool call -> final answer
    async def fake_caps(force=False):
        return Capabilities(reachable=True, tools=True, json_object=True)

    async def fake_chat_json(task, system, user_q, schema=None, max_tokens=200, strict=False):
        return JSONResult(
            ok=True, data={"q": user_q, "category": None, "region": None}, mode="json_object"
        )

    async def fake_chat(messages, model, task=None, temperature=0.2, tools=None,
                        tool_choice=None):
        if len(messages) == 2:  # first call -> the model searches
            return {
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {
                            "name": "search_suppliers",
                            "arguments": json.dumps({"query": "sugar"}),
                        },
                    }
                ],
                "content": "",
            }
        return {"tool_calls": [], "content": "Нашёл поставщика сахара в Гомеле."}

    monkeypatch.setattr(agent.llm, "probe_capabilities", fake_caps)
    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = override_user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            resp = await c.post("/agent/ask", json={"query": "где купить сахар Гомель оптом?"})
            assert resp.status_code == 200, resp.text
            body = resp.json()
            assert body["action"] == "search"
            assert body["tool_mode"] == "native"
            # unified contract shape: result.suppliers (list of supplier cards)
            items = body["result"]["suppliers"]
            assert len(items) >= 1
            price = items[0]["price_value"]
            assert isinstance(price, (int, float)) and not isinstance(price, bool)
            assert price == 50.0
            assert items[0]["data_completeness"] == 0.75
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)