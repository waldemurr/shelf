"""§4: agent consent flow, unified contract, cache, rate limits."""

import json

import pytest

import app.ai.agent as agent
from app.ai.client import Capabilities, JSONResult


class FakeRedis:
    """Minimal redis stand-in for cache + cooldown keys."""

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

    async def flush(self):
        pass

    async def commit(self):
        pass


@pytest.fixture()
def agent_env(monkeypatch):
    """Fake redis + captured queue enqueues; returns (redis, enqueued)."""
    redis = FakeRedis()
    enqueued: list = []

    async def get_redis():
        return redis

    async def fake_enqueue(topic, payload):
        enqueued.append((topic, payload))

    monkeypatch.setattr(agent.queue, "redis_client", get_redis)
    monkeypatch.setattr(agent.queue, "enqueue", fake_enqueue)
    return redis, enqueued


@pytest.fixture()
def no_llm(monkeypatch):
    """Filter extraction stubbed at the client level."""

    async def fake_chat_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return JSONResult(
            ok=True, data={"q": user, "category": None, "region": None}, mode="json_object"
        )

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)


def patch_caps(monkeypatch, tools: bool) -> None:
    async def fake_caps(force=False):
        return Capabilities(reachable=True, tools=tools, json_object=True)

    monkeypatch.setattr(agent.llm, "probe_capabilities", fake_caps)


# ---- tool-level consent ------------------------------------------------------


async def test_start_discovery_refuses_without_confirm(agent_env, no_llm):
    result = await agent._exec_tool(
        FakeDb(),
        "start_discovery",
        {"query": "мука", "confirmed": True},
        confirm_discovery=False,
        user_id="u1",
    )
    assert result["started"] is False
    assert "not confirmed" in result["refused"]


async def test_start_discovery_refuses_without_tool_confirmed(agent_env, no_llm):
    result = await agent._exec_tool(
        FakeDb(),
        "start_discovery",
        {"query": "мука"},  # `confirmed` missing
        confirm_discovery=True,
        user_id="u1",
    )
    assert result["started"] is False


async def test_confirmed_start_enqueues_run(agent_env, no_llm):
    redis, enqueued = agent_env
    result = await agent._exec_tool(
        FakeDb(),
        "start_discovery",
        {"query": "мука", "region": "RU", "confirmed": True},
        confirm_discovery=True,
        user_id="u1",
    )
    assert result["started"] is True
    assert result["run_id"]
    assert enqueued and enqueued[0][0] == "discover.requests"
    assert redis.store.get("agent:discover:u1") == "1"  # cooldown armed


async def test_propose_discovery_never_starts(agent_env, no_llm):
    result = await agent._exec_tool(
        FakeDb(),
        "propose_discovery",
        {"query": "мука", "rationale": "few results"},
        confirm_discovery=True,
        user_id="u1",
    )
    assert result == {"proposed": True, "query": "мука", "region": None, "rationale": "few results"}


# ---- rate limit ---------------------------------------------------------------


async def test_rate_limited_start_raises(agent_env, no_llm):
    redis, _ = agent_env
    redis.ttls["agent:discover:u1"] = 599
    with pytest.raises(agent.DiscoveryRateLimited) as exc:
        await agent._exec_tool(
            FakeDb(),
            "start_discovery",
            {"query": "мука", "confirmed": True},
            confirm_discovery=True,
            user_id="u1",
        )
    assert exc.value.retry_after == 599


# ---- unified contract ----------------------------------------------------------


async def test_native_mode_proposes_and_stops(monkeypatch, agent_env, no_llm):
    """A low-yield situation leads to propose_discovery and NO start."""
    _, enqueued = agent_env
    patch_caps(monkeypatch, tools=True)
    orig_exec = agent._exec_tool

    async def fake_chat(messages, model, task=None, temperature=0.2, tools=None,
                        tool_choice=None):
        if len(messages) == 2:  # first call -> the model proposes
            return {
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {
                            "name": "propose_discovery",
                            "arguments": json.dumps(
                                {
                                    "query": "мука",
                                    "region": "RU",
                                    "rationale": "only 2 known suppliers",
                                }
                            ),
                        },
                    },
                ],
                "content": "",
            }
        return {"tool_calls": [], "content": "Предлагаю запустить поиск новых поставщиков."}

    async def exec_propose(db, name, args, confirm, user_id, client=None, user_role=None):
        assert name == "propose_discovery"
        return await orig_exec(db, name, args, confirm, user_id, client=client)

    monkeypatch.setattr(agent.llm, "chat", fake_chat)
    monkeypatch.setattr(agent, "_exec_tool", exec_propose)

    res = await agent.run_agent(
        FakeDb(), "где купить муку оптом?", confirm_discovery=False, user_id="u1"
    )
    assert res["tool_mode"] == "native"
    for key in (
        "action",
        "filters",
        "result",
        "rationale",
        "tool_mode",
        "tools_unavailable_reason",
    ):
        assert key in res
    assert res["action"] == "propose_discovery"
    assert res["result"]["proposed"] is True
    assert res["result"]["awaiting_confirmation"] is True
    assert not enqueued  # nothing was started


async def test_fallback_mode_same_unified_shape(monkeypatch, agent_env, no_llm):
    """Forced json_fallback mode produces the same top-level contract."""
    patch_caps(monkeypatch, tools=False)

    async def fake_chat_json(task, system, user, schema=None, max_tokens=512, strict=False):
        if "Extract structured search filters" in system:  # filter extraction call
            return JSONResult(
                ok=True, data={"q": user, "category": None, "region": None}, mode="json_object"
            )
        assert "propose_discovery" in system
        return JSONResult(
            ok=True,
            data={
                "action": "propose_discovery",
                "params": {"query": "мука", "region": "RU"},
                "rationale": "мало результатов",
            },
            mode="json_object",
        )

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)

    res = await agent.run_agent(FakeDb(), "мука оптом", confirm_discovery=False, user_id="u1")
    assert res["tool_mode"] == "json_fallback"
    assert res["tools_unavailable_reason"] == "provider does not support function calling"
    for key in (
        "action",
        "filters",
        "result",
        "rationale",
        "tool_mode",
        "tools_unavailable_reason",
    ):
        assert key in res
    assert res["action"] == "propose_discovery"
    assert res["result"]["proposed"] is True


async def test_fallback_start_without_confirm_degrades_to_proposal(monkeypatch, agent_env, no_llm):
    patch_caps(monkeypatch, tools=False)
    _, enqueued = agent_env

    async def fake_chat_json(task, system, user, schema=None, max_tokens=512, strict=False):
        return JSONResult(
            ok=True,
            data={
                "action": "start_discovery",
                "params": {"query": "мука"},
                "rationale": "user seemed eager",
            },
            mode="json_object",
        )

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)
    res = await agent.run_agent(FakeDb(), "мука оптом!!", confirm_discovery=False, user_id="u1")
    assert res["action"] == "propose_discovery"  # refused and degraded to a proposal
    assert res["result"]["proposed"] is True
    assert not enqueued


# ---- filters cache ----------------------------------------------------------


async def test_filters_cache_hit_skips_llm(monkeypatch, agent_env):
    redis, _ = agent_env
    calls = []

    async def fake_chat_json(task, system, user, schema=None, max_tokens=200, strict=False):
        calls.append(user)
        return JSONResult(
            ok=True, data={"q": user, "category": None, "region": None}, mode="json_object"
        )

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)

    f1 = await agent._extract_filters("Мука оптом в Казани", None)
    assert calls == ["Мука оптом в Казани"]
    f2 = await agent._extract_filters("Мука оптом в Казани", None)  # identical query
    assert calls == ["Мука оптом в Казани"]  # cache hit: no second LLM call
    assert f1 == f2
    assert len(redis.store) == 1
    await agent._extract_filters("Сахар оптом", None)  # different query -> new call
    assert len(calls) == 2


# ---- R14: result_refs in the unified contract --------------------------------


async def test_result_refs_present_in_native_and_fallback(monkeypatch, agent_env, no_llm):
    """R14: both tool modes emit result_refs whose ids MATCH the result ids —
    search → supplier chips; start/get discovery → a run chip."""
    # native: search returns one supplier, then the loop ends
    patch_caps(monkeypatch, tools=True)

    async def fake_chat(messages, model, task=None, temperature=0.2, tools=None,
                        tool_choice=None, max_tokens=None, response_format=None):
        if len(messages) == 2:
            return {
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {
                            "name": "search_suppliers",
                            "arguments": json.dumps({"query": "молоко"}),
                        },
                    },
                ],
                "content": "",
            }
        return {"tool_calls": [], "content": "Нашёл одну карточку."}

    async def exec_search(db, name, args, confirm, user_id, client=None, user_role=None):
        return {"suppliers": [{"id": "sup-1", "name": "Молочка"}], "count": 1}

    monkeypatch.setattr(agent.llm, "chat", fake_chat)
    monkeypatch.setattr(agent, "_exec_tool", exec_search)

    res = await agent.run_agent(FakeDb(), "молоко оптом", confirm_discovery=False, user_id="u1")
    assert res["tool_mode"] == "native"
    refs = res["result_refs"]
    assert refs and refs[0]["kind"] == "supplier"
    assert refs[0]["id"] == "sup-1"  # matches the result id
    assert refs[0]["label"] == "Молочка"

    # fallback: get_discovery_status run chip
    patch_caps(monkeypatch, tools=False)

    async def fake_chat_json(task, system, user, schema=None, max_tokens=512, strict=False):
        if "Extract structured search filters" in system:
            return JSONResult(ok=True, data={"q": user, "category": None, "region": None})
        return JSONResult(
            ok=True,
            data={"action": "get_discovery_status",
                  "params": {"run_id": "11111111-2222-3333-4444-555555555555"}},
        )

    async def exec_status(db, name, args, confirm, user_id, client=None, user_role=None):
        return {"run_id": "11111111-2222-3333-4444-555555555555", "status": "done",
                "sources_new": 3, "sources_existing": 1}

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(agent, "_exec_tool", exec_status)

    res2 = await agent.run_agent(FakeDb(), "статус поиска", confirm_discovery=False, user_id="u1")
    assert res2["tool_mode"] == "json_fallback"
    refs2 = res2["result_refs"]
    assert refs2 and refs2[0]["kind"] == "discovery_run"
    # fallback nests the tool result: contract.result = {"result": {...}, "answer": ...}
    assert refs2[0]["id"] == res2["result"]["result"]["run_id"]
