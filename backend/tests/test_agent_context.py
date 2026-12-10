"""Q-015: agent conversation memory — session history reaches the LLM in both
tool modes, and a bare confirm_discovery=true resolves against the proposal
persisted in the session (the "запускай" loop is dead)."""

from __future__ import annotations

import json
import uuid

import pytest

import app.ai.agent as agent
from app.ai.client import Capabilities, JSONResult
from app.api.routers import agent as agent_router
from app.api.routers import agent_history as ah
from app.core.config import settings
from app.db.models import DiscoveryRun, User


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


def patch_caps(monkeypatch, tools: bool = True) -> None:
    async def fake_caps(force=False):
        return Capabilities(reachable=True, tools=tools, json_object=True)

    monkeypatch.setattr(agent.llm, "probe_capabilities", fake_caps)


async def _user(db_session) -> User:
    u = User(email=f"ctx-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x", role="manager")  # R17: buyers cannot start runs
    db_session.add(u)
    await db_session.flush()
    return u


SEARCH_CONTRACT = {
    "action": "search",
    "filters": {"q": "кондитерские изделия", "category": None, "region": None},
    "result": {"items": [], "suppliers": [], "count": 2},
    "rationale": "нашлось мало поставщиков",
    "tool_mode": "native",
    "tools_unavailable_reason": None,
}

PROPOSAL_CONTRACT = {
    "action": "propose_discovery",
    "filters": {"q": "кондитерские изделия в Орше", "category": None, "region": "BY"},
    "result": {
        "proposed": True,
        "query": "кондитерские изделия в Орше",
        "region": "BY",
        "rationale": "only 2 known suppliers",
        "awaiting_confirmation": True,
    },
    "rationale": "нашлось мало поставщиков",
    "tool_mode": "native",
    "tools_unavailable_reason": None,
}


# ---- contract -> display text ----------------------------------------------------


def test_contract_display_text_mirrors_frontend():
    """Backend mirror of Ask.tsx responseText: short text, never raw tool JSON."""
    text = ah.contract_display_text(PROPOSAL_CONTRACT)
    assert "Запустить поиск новых поставщиков (BY)?" in text
    assert "нашлось мало" in text
    assert "tool_mode" not in text and "{" not in text

    started = {
        **PROPOSAL_CONTRACT,
        "action": "start_discovery",
        "result": {"started": True, "run_id": "r-1", "status": "pending"},
    }
    assert "run_id r-1" in ah.contract_display_text(started)

    status = {**PROPOSAL_CONTRACT, "action": "get_discovery_status", "result": {
        "status": "done", "sources_new": 3, "sources_existing": 1}}
    assert "новых источников: 3" in ah.contract_display_text(status)

    assert "Найдено поставщиков в базе: 2" in ah.contract_display_text(SEARCH_CONTRACT)
    empty = {**SEARCH_CONTRACT, "result": {"count": 0}}
    assert "В базе меньше 0" in ah.contract_display_text(empty)
    answer = {**PROPOSAL_CONTRACT, "action": "answer", "result": {"answer": "готово"}}
    assert ah.contract_display_text(answer) == "готово"


# ---- load_history ----------------------------------------------------------------


async def test_load_history_projects_contracts(db_session):
    """Stored contracts become compact chat turns: user text + display text."""
    u = await _user(db_session)
    uid, sid = u.id, None
    s1 = await ah.persist_exchange(
        db_session, u.id, None, "кондитерские изделия в Орше?", SEARCH_CONTRACT
    )
    sid = s1.id
    await ah.persist_exchange(db_session, u.id, sid, "запускай", PROPOSAL_CONTRACT)
    db_session.expire_all()  # force re-reads; captured ids avoid expired refreshes

    hist = await ah.load_history(db_session, uid, sid)
    assert [h["role"] for h in hist] == ["user", "assistant", "user", "assistant"]
    assert hist[0]["content"] == "кондитерские изделия в Орше?"
    assert hist[1]["content"] == (
        "Найдено поставщиков в базе: 2. нашлось мало поставщиков"
    )
    assert "Запустить поиск новых поставщиков (BY)?" in hist[3]["content"]
    for h in hist:
        assert "{" not in h["content"]  # no raw tool JSON reaches the model


async def test_load_history_budget_and_foreign_session(db_session, monkeypatch):
    u = await _user(db_session)
    s = await ah.persist_exchange(db_session, u.id, None, "вопрос 1", SEARCH_CONTRACT)
    for i in range(2, 6):
        await ah.persist_exchange(db_session, u.id, s.id, f"вопрос {i}", SEARCH_CONTRACT)

    monkeypatch.setattr(settings, "AGENT_HISTORY_MAX_MESSAGES", 4)
    hist = await ah.load_history(db_session, u.id, s.id)
    assert len(hist) == 4  # only the LAST N turns, oldest-first
    assert hist[0]["content"] == "вопрос 4"

    # a session that belongs to someone else yields nothing (and never raises)
    b = await _user(db_session)
    assert await ah.load_history(db_session, b.id, s.id) == []
    assert await ah.load_history(db_session, u.id, uuid.uuid4()) == []


async def test_load_history_truncates_giant_messages(db_session, monkeypatch):
    u = await _user(db_session)
    monkeypatch.setattr(settings, "AGENT_HISTORY_MAX_MESSAGE_CHARS", 50)
    s = await ah.persist_exchange(db_session, u.id, None, "x" * 500, SEARCH_CONTRACT)
    hist = await ah.load_history(db_session, u.id, s.id)
    assert all(len(h["content"]) <= 50 for h in hist)


async def test_last_pending_proposal(db_session):
    u = await _user(db_session)
    assert await ah.last_pending_proposal(db_session, uuid.uuid4()) is None

    s = await ah.persist_exchange(db_session, u.id, None, "первый", SEARCH_CONTRACT)
    assert await ah.last_pending_proposal(db_session, s.id) is None
    await ah.persist_exchange(db_session, u.id, s.id, "запускай", PROPOSAL_CONTRACT)
    proposal = await ah.last_pending_proposal(db_session, s.id)
    assert proposal == {"query": "кондитерские изделия в Орше", "region": "BY"}


# ---- /agent/ask wiring -------------------------------------------------------------


async def test_ask_passes_history_and_proposal_to_run_agent(db_session, monkeypatch):
    """Second ask in a session replays prior turns; confirm resolves the proposal."""
    u = await _user(db_session)
    seen: dict = {}
    calls: list = []

    async def fake_run_agent(db, query, confirm_discovery=False, user_id=None, client=None, user_role=None,
                             history=None, proposal=None):
        calls.append(1)
        # second ask proposes a discovery run; the proposal must be persisted
        contract = PROPOSAL_CONTRACT if len(calls) == 2 else SEARCH_CONTRACT
        seen.setdefault("calls", []).append(
            {"query": query, "history": list(history or []), "proposal": proposal}
        )
        return contract

    monkeypatch.setattr(agent_router, "run_agent", fake_run_agent)

    res1 = await agent_router.ask(
        agent_router.AgentAskIn(query="где купить конфеты?"), db_session, u
    )
    assert seen["calls"][0]["history"] == []  # fresh session, nothing to replay
    sid = uuid.UUID(res1["session_id"])

    await agent_router.ask(
        agent_router.AgentAskIn(query="а в минске?", session_id=sid), db_session, u
    )
    hist = seen["calls"][1]["history"]
    assert [h["role"] for h in hist] == ["user", "assistant"]
    assert hist[0]["content"] == "где купить конфеты?"
    assert seen["calls"][1]["proposal"] is None  # no confirm -> proposal not loaded

    await agent_router.ask(
        agent_router.AgentAskIn(query="запускай", session_id=sid, confirm_discovery=True),
        db_session,
        u,
    )
    call = seen["calls"][2]
    # the proposal persisted by the second ask is recovered from the session
    assert call["proposal"] == {"query": "кондитерские изделия в Орше", "region": "BY"}


# ---- run_agent: history into the LLM context ---------------------------------------


async def test_native_mode_replays_history_between_system_and_user(monkeypatch, agent_env):
    patch_caps(monkeypatch, tools=True)
    seen: list = []

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return JSONResult(ok=True, data={"q": user, "category": None, "region": None},
                          mode="json_object")

    async def fake_chat(messages, model, **kw):
        seen.append(messages)
        return {"tool_calls": [], "content": "Понял, продолжаем с кондитерскими изделиями."}

    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    history = [
        {"role": "user", "content": "где купить кондитерские изделия в Орше?"},
        {"role": "assistant", "content": "Найдено поставщиков в базе: 2. нашлось мало."},
    ]
    res = await agent.run_agent(FakeDb(), "запускай", user_id="u1", history=history)
    assert res["action"] == "answer"  # the model answered with context, no re-ask
    msgs = seen[0]
    assert msgs[0]["role"] == "system"
    assert [m["role"] for m in msgs[1:3]] == ["user", "assistant"]  # history in between
    current = msgs[3]  # [-1] is the appended model message, [-2] after it is the query
    assert current["role"] == "user" and current["content"] == "запускай"


async def test_fallback_mode_replays_history(monkeypatch, agent_env):
    patch_caps(monkeypatch, tools=False)
    monkeypatch.setattr(settings, "LLM_MODEL", "test-model")
    seen: list = []

    async def fake_chat(messages, model, **kw):
        seen.append(messages)
        return {"content": json.dumps(
            {"action": "answer", "answer": "продолжаем", "rationale": "с контекстом"})}

    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    history = [{"role": "user", "content": "где купить муку?"}]
    res = await agent.run_agent(
        FakeDb(), "а сахара?", user_id="u1", history=history
    )
    assert res["action"] == "answer"
    msgs = seen[-1]  # the decision call (after the capability probe)
    assert [m["role"] for m in msgs] == ["system", "user", "user"]
    assert msgs[1]["content"] == "где купить муку?"


async def test_run_agent_drops_malformed_history(monkeypatch, agent_env):
    """R10: a broken history payload degrades to none, never crashes the ask."""
    patch_caps(monkeypatch, tools=True)
    seen: list = []

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return JSONResult(ok=True, data={"q": user, "category": None, "region": None},
                          mode="json_object")

    async def fake_chat(messages, model, **kw):
        seen.append(messages)
        return {"tool_calls": [], "content": "ок"}

    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    bad_history = [
        {"role": "tool", "content": json.dumps({"raw": "json"})},  # not a chat role
        {"role": "user"},  # no content
        "не словарь",
        {"role": "assistant", "content": "  "},
        {"role": "user", "content": "нормальный вопрос"},
    ]
    res = await agent.run_agent(FakeDb(), "вопрос", user_id="u1", history=bad_history)
    assert res["action"] == "answer"
    msgs = seen[0]
    # history entries + the current query survive; everything malformed is gone
    assert [m for m in msgs[1:] if m.get("role") in {"user", "assistant"}] == [
        {"role": "user", "content": "нормальный вопрос"},
        {"role": "user", "content": "вопрос"},
    ]


async def test_extract_filters_gets_conversation_context(monkeypatch, agent_env):
    """Short follow-ups extract filters against the recent turns, not garbage."""
    redis, _ = agent_env
    seen_users: list = []

    async def fake_chat_json(task, system, user, schema=None, max_tokens=200, strict=False):
        seen_users.append(user)
        q = "кондитерские изделия в Орше" if "Conversation so far" in user else user
        return JSONResult(ok=True, data={"q": q, "category": None, "region": "BY"},
                          mode="json_object")

    monkeypatch.setattr(agent.llm, "chat_json", fake_chat_json)

    history = [
        {"role": "user", "content": "где купить кондитерские изделия в Орше?"},
        {"role": "assistant", "content": "Найдено поставщиков в базе: 2."},
    ]
    filters = await agent._extract_filters("запускай", None, history=history)
    assert "Conversation so far" in seen_users[0]
    assert "где купить кондитерские изделия в Орше?" in seen_users[0]
    assert filters["q"] == "кондитерские изделия в Орше"
    # cache key differs per history: the same bare follow-up in another session
    # (no history) does not hit this entry
    assert len(redis.store) == 1
    plain = await agent._extract_filters("запускай", None)
    assert plain["q"] == "запускай"
    assert len(redis.store) == 2


# ---- confirm flow: the proposal drives the run -------------------------------------


class FakeDb:
    """Minimal stand-in for run_agent unit tests that never hit the tools."""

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


async def test_confirm_starts_run_with_proposal_query_and_region(
    db_session, monkeypatch, agent_env
):
    """THE regression (Q-015): user asks -> agent proposes -> user says
    "запускай" -> start_discovery runs with the PROPOSAL's query/region, no
    re-asking. Full router path with the real run_agent."""
    _redis, enqueued = agent_env
    u = await _user(db_session)

    s = await ah.persist_exchange(
        db_session, u.id, None, "где купить кондитерские изделия в Орше?", SEARCH_CONTRACT
    )
    sid = s.id
    await ah.persist_exchange(db_session, u.id, sid, "запускай?", PROPOSAL_CONTRACT)

    patch_caps(monkeypatch, tools=True)
    seen_messages: list = []

    async def fake_chat(messages, model, **kw):
        seen_messages.append(messages)
        if len(seen_messages) == 1:
            system = messages[0]["content"]
            # the ACTUAL proposal must be in the prompt — no "the same query"
            assert "кондитерские изделия в Орше" in system
            assert "APPROVED" in system
            return {
                "tool_calls": [
                    {
                        "id": "c1",
                        "function": {
                            "name": "start_discovery",
                            "arguments": json.dumps(
                                {"query": "кондитерские изделия в Орше",
                                 "region": "BY", "confirmed": True}
                            ),
                        },
                    }
                ],
                "content": "",
            }
        return {"tool_calls": [], "content": "Запустил поиск новых поставщиков."}

    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    res = await agent_router.ask(
        agent_router.AgentAskIn(query="запускай", session_id=sid, confirm_discovery=True),
        db_session,
        u,
    )
    assert res["action"] == "start_discovery"
    assert enqueued and enqueued[0][0] == "discover.requests"
    run = await db_session.get(DiscoveryRun, uuid.UUID(enqueued[0][1]["run_id"]))
    assert run is not None
    assert run.query == "кондитерские изделия в Орше"  # proposal, not "запускай"
    assert run.region == "BY"
    # filters skip extraction on a confirmed proposal: no garbage from "запускай"
    assert res["filters"]["q"] == "кондитерские изделия в Орше"
    assert res["filters"]["region"] == "BY"


async def test_confirm_without_stored_proposal_keeps_generic_note(monkeypatch, agent_env):
    """confirm=true with no stored proposal still works (generic injection)."""
    _redis, _enqueued = agent_env

    async def ok_json(task, system, user, schema=None, max_tokens=200, strict=False):
        return JSONResult(ok=True, data={"q": user, "category": None, "region": None},
                          mode="json_object")

    seen: list = []

    async def fake_chat(messages, model, **kw):
        seen.append(messages[0]["content"])
        if len(seen) == 1:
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
        return {"tool_calls": [], "content": "Запущено."}  # loop ends, no re-call

    patch_caps(monkeypatch, tools=True)
    monkeypatch.setattr(agent.llm, "chat_json", ok_json)
    monkeypatch.setattr(agent.llm, "chat", fake_chat)

    res = await agent.run_agent(
        FakeDb(), "запускай", confirm_discovery=True, user_id="u1", proposal=None
    )
    assert res["action"] == "start_discovery"
    assert "APPROVED" in seen[0]
    assert "the same query" in seen[0]  # generic fallback injection intact


async def test_history_load_failure_degrades_ask(monkeypatch):
    """A history DB hiccup must never 500 the ask (R10 + Q-015)."""
    from app.api.routers import agent as router

    class FakeDb:
        pass

    class FakeUser:
        role = "manager"
        id = "u1"

    seen: dict = {}

    async def exploding_history(db, user_id, session_id):
        raise RuntimeError("agent_messages exploded")

    async def fake_run_agent(db, query, confirm_discovery=False, user_id=None, client=None, user_role=None,
                             history=None, proposal=None):
        seen["history"] = history
        seen["proposal"] = proposal
        return agent._unified("answer", {}, {"answer": "ок"}, "", "native")

    monkeypatch.setattr(router, "load_history", exploding_history)
    monkeypatch.setattr(router, "run_agent", fake_run_agent)
    sid = uuid.uuid4()
    res = await router.ask(
        router.AgentAskIn(query="тест", session_id=sid, confirm_discovery=True),
        FakeDb(),
        FakeUser(),
    )
    assert res["action"] == "answer"
    assert seen["history"] == []  # degraded to no history
    assert seen["proposal"] is None
