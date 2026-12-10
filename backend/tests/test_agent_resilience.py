"""R10: agent resilience — any LLM/parse/transport/BYO failure degrades to the
unified fallback contract (HTTP-shape response, empty items, user-facing
rationale) instead of a 500. DiscoveryRateLimited stays a raised exception:
it is the consent/cooldown contract, mapped to 429 by the router.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import app.ai.agent as agent
from app.ai.client import Capabilities, JSONResult, LLMClient, LLMError, LLMOutputError
from app.core.config import settings


class FakeRedis:
    def __init__(self) -> None:
        self.store: dict = {}
        self.ttls: dict = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value
        if ex:
            self.ttls[key] = ex

    async def ttl(self, key):
        return self.ttls.get(key, -1)


class FakeDb:
    async def execute(self, q):
        class R:
            def scalars(self):
                return self

            def all(self):
                return []

            def first(self):
                return None

        return R()

    def add(self, obj):
        pass

    async def commit(self):
        pass


@pytest.fixture()
def agent_env(monkeypatch):
    """Fake redis + captured enqueues; returns (redis, enqueued)."""
    redis = FakeRedis()
    enqueued: list = []

    async def get_redis():
        return redis

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    monkeypatch.setattr(agent.queue, "redis_client", get_redis)
    monkeypatch.setattr(agent.queue, "enqueue", fake_enqueue)
    return redis, enqueued


def patch_caps(monkeypatch, tools: bool = True, reachable: bool = True) -> None:
    async def fake_caps(force=False):
        return Capabilities(reachable=reachable, tools=tools, json_object=True)

    monkeypatch.setattr(agent.llm, "probe_capabilities", fake_caps)


async def ok_filters(task, system, user, schema=None, max_tokens=200, strict=False):
    return JSONResult(
        ok=True, data={"q": user, "category": None, "region": None}, mode="json_object"
    )


CONTRACT_KEYS = (
    "action",
    "filters",
    "result",
    "rationale",
    "tool_mode",
    "tools_unavailable_reason",
)


# ---- client: strict chat_json ------------------------------------------------


@pytest.fixture()
def strict_client(monkeypatch):
    monkeypatch.setattr(settings, "LLM_MODEL", "test-model")
    return LLMClient(base_url="http://localhost:9/v1", api_key="x", model="test-model")


async def test_chat_json_strict_retries_then_parses(monkeypatch, strict_client):
    calls: list = []

    async def fake_caps(force=False):
        return Capabilities(reachable=True, json_object=True)

    async def fake_chat(messages, model, **kw):
        calls.append(messages)
        if len(calls) == 1:
            return {"content": "вот вам не-JSON ответ"}  # garbage first attempt
        return {"content": '{"action": "search"}'}

    monkeypatch.setattr(strict_client, "probe_capabilities", fake_caps)
    monkeypatch.setattr(strict_client, "chat", fake_chat)
    res = await strict_client.chat_json("agent", "sys", "usr", strict=True)
    assert res.ok and res.data == {"action": "search"}
    assert len(calls) == 2  # exactly one retry
    assert "not valid JSON" in calls[1][0]["content"]  # harsher reminder sent


async def test_chat_json_strict_raises_typed_error(monkeypatch, strict_client):
    calls: list = []

    async def fake_caps(force=False):
        return Capabilities(reachable=True, json_object=True)

    async def fake_chat(messages, model, **kw):
        calls.append(messages)
        return {"content": "still not json"}

    monkeypatch.setattr(strict_client, "probe_capabilities", fake_caps)
    monkeypatch.setattr(strict_client, "chat", fake_chat)
    with pytest.raises(LLMOutputError):
        await strict_client.chat_json("agent", "sys", "usr", strict=True)
    assert len(calls) == 2


async def test_chat_json_strict_wraps_transport_error(monkeypatch, strict_client):
    async def fake_caps(force=False):
        return Capabilities(reachable=True, json_object=True)

    async def fake_chat(messages, model, **kw):
        raise LLMError("connection reset")

    monkeypatch.setattr(strict_client, "probe_capabilities", fake_caps)
    monkeypatch.setattr(strict_client, "chat", fake_chat)
    with pytest.raises(LLMOutputError):
        await strict_client.chat_json("agent", "sys", "usr", strict=True)


async def test_chat_json_non_strict_keeps_legacy_result(monkeypatch, strict_client):
    """Pipeline callers (discovery classifier etc.) still get ok=False, no raise."""
    calls: list = []

    async def fake_caps(force=False):
        return Capabilities(reachable=True, json_object=True)

    async def fake_chat(messages, model, **kw):
        calls.append(messages)
        return {"content": "garbage"}

    monkeypatch.setattr(strict_client, "probe_capabilities", fake_caps)
    monkeypatch.setattr(strict_client, "chat", fake_chat)
    res = await strict_client.chat_json("classifier", "sys", "usr")
    assert res.ok is False
    assert len(calls) == 1  # no retry in legacy mode


# ---- run_agent: degradation contract -------------------------------------------


async def test_unreachable_provider_returns_contract_not_raise(monkeypatch, agent_env):
    """LLM endpoint down -> HTTP-shaped fallback contract (the old code raised
    LLMError -> 502)."""
    patch_caps(monkeypatch, reachable=False)
    res = await agent.run_agent(FakeDb(), "где купить сахар?", user_id="u1")
    for key in CONTRACT_KEYS:
        assert key in res
    assert res["action"] == "search"
    assert res["result"] == {"items": []}
    assert res["rationale"] == agent._R10_GENERIC_RU
    assert res["tool_mode"] == "json_fallback"
    assert res["tools_unavailable_reason"] == "LLMError"
    assert agent._AGENT_ERRORS["LLMError"] >= 1  # counter bumped


async def test_llm_output_error_returns_contract(monkeypatch, agent_env):
    """Malformed model JSON even after the strict retry -> contract, no 500."""
    patch_caps(monkeypatch, tools=False)

    async def garbage_json(task, system, user, schema=None, max_tokens=512, strict=False):
        raise LLMOutputError("task=agent: unparseable JSON after strict retry")

    monkeypatch.setattr(agent.llm, "chat_json", garbage_json)
    res = await agent.run_agent(FakeDb(), "мука оптом", user_id="u1")
    assert res["action"] == "search"
    assert res["result"] == {"items": []}
    assert "переформулировать" in res["rationale"]
    assert res["tool_mode"] == "json_fallback"
    assert res["tools_unavailable_reason"] == "LLMOutputError"
    assert agent._AGENT_ERRORS["LLMOutputError"] >= 1


async def test_native_loop_crash_returns_contract(monkeypatch, agent_env):
    """A crash mid-tool-loop (e.g. DB hiccup) degrades instead of 500."""
    patch_caps(monkeypatch, tools=True)

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return await ok_filters(task, system, user)

    async def exploding_chat(messages, model, **kw):
        raise RuntimeError("db connection lost")

    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", exploding_chat)
    res = await agent.run_agent(FakeDb(), "мука оптом", user_id="u1")
    assert res["action"] == "search"
    assert res["result"] == {"items": []}
    assert res["tool_mode"] == "native"
    assert res["tools_unavailable_reason"] == "RuntimeError"


async def test_agent_timeout_returns_timeout_contract(monkeypatch, agent_env):
    patch_caps(monkeypatch, tools=True)
    monkeypatch.setattr(settings, "AGENT_LLM_TIMEOUT_SECONDS", 1)

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return await ok_filters(task, system, user)

    async def slow_chat(messages, model, **kw):
        await asyncio.sleep(5)  # far beyond the per-request budget

    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", slow_chat)
    res = await agent.run_agent(FakeDb(), "мука оптом", user_id="u1")
    assert res["action"] == "search"
    assert res["result"] == {"items": []}
    assert res["tools_unavailable_reason"] == "TimeoutError"
    assert res["rationale"] == agent._R10_TIMEOUT_RU


async def test_rate_limit_still_propagates(monkeypatch, agent_env):
    """The 429 consent contract is not swallowed by the resilience wrapper."""
    redis, enqueued = agent_env
    redis.ttls["agent:discover:u1"] = 599  # cooldown active
    patch_caps(monkeypatch, tools=True)

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return await ok_filters(task, system, user)

    async def fake_chat(messages, model, **kw):
        return {
            "tool_calls": [
                {
                    "id": "c1",
                    "function": {
                        "name": "start_discovery",
                        "arguments": json.dumps({"query": "мука", "confirmed": True}),
                    },
                }
            ],
            "content": "",
        }

    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", fake_chat)
    with pytest.raises(agent.DiscoveryRateLimited):
        await agent.run_agent(FakeDb(), "мука оптом", confirm_discovery=True, user_id="u1")
    assert not enqueued


async def test_filter_extraction_failure_degrades_to_raw_query(monkeypatch, agent_env):
    """strict chat_json raising LLMOutputError inside filter extraction must not
    kill the ask: filters fall back to the raw query and the flow continues."""
    patch_caps(monkeypatch, tools=False)
    seen_systems: list[str] = []

    async def fail_filters_ok_decision(
        task, system, user, schema=None, max_tokens=512, strict=False
    ):
        if "Extract structured search filters" in system:
            raise LLMOutputError("filters: garbage twice")
        seen_systems.append(system)
        return JSONResult(
            ok=True,
            data={"action": "search", "params": {"query": user}, "rationale": "ищу"},
            mode="json_object",
        )

    async def no_summary(task, system, user, max_tokens=300):
        return "готово"

    monkeypatch.setattr(agent.llm, "chat_json", fail_filters_ok_decision)
    monkeypatch.setattr(agent.llm, "chat_text", no_summary)
    res = await agent.run_agent(FakeDb(), "мука оптом", user_id="u1")
    assert res["action"] == "search"
    assert res["filters"]["q"] == "мука оптом"  # raw query survived the LLM failure
    assert len(seen_systems) == 1  # the fallback decision call still ran


# ---- router: BYO resolver fallback ---------------------------------------------


async def test_ask_falls_back_to_system_client_when_byo_resolver_crashes(monkeypatch):
    from app.api.routers import agent as agent_router

    class FakeDb:
        pass

    class FakeUser:
        id = "u1"
        role = "manager"

    seen: dict = {}

    async def exploding_resolve(db, user_id, task="agent"):
        raise RuntimeError("fernet exploded")

    async def fake_run_agent(db, query, confirm_discovery=False, user_id=None, client=None, user_role=None,
                             history=None, proposal=None):
        seen["client"] = client
        return agent._unified("answer", {}, {"answer": "ок"}, "", "native")

    monkeypatch.setattr(agent_router, "resolve_client", exploding_resolve)
    monkeypatch.setattr(agent_router, "run_agent", fake_run_agent)
    res = await agent_router.ask(
        agent_router.AgentAskIn(query="тест"), FakeDb(), FakeUser()
    )
    assert seen["client"] is agent_router.llm  # system client, no exception
    assert res["action"] == "answer"
    assert "byo_warning" not in res
