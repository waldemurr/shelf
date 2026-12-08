"""Qwen4 config-matrix counters and opt-in payload knobs.

Covers the three matrix contract points:
1. stats.llm.malformed_json increments when structured output is unparseable;
2. stats.llm.tool_call_schema_failures increments when a native tool call fails
   validation against the tool's parameters (and the call is NOT executed);
3. response_format / chat_template_kwargs are passed through to the wire when
   configured, and not sent when unset (auto defaults).
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI, Request

import app.ai.agent as agent
from app.ai.client import (
    Capabilities,
    JSONResult,
    LLMClient,
    start_usage_tracking,
    stop_usage_tracking,
)


def _msg(content: str = "ok", tool_calls: list | None = None) -> dict:
    m: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        m["tool_calls"] = tool_calls
        m["content"] = None
    return {"id": "c1", "object": "chat.completion", "message": m}


def make_server(*, content: str = '{"ok": true}'):
    """Fake endpoint that echoes structured content and records request payloads."""
    app = FastAPI()
    payloads: list[dict] = []

    @app.post("/v1/chat/completions")
    async def completions(req: Request):
        payload = await req.json()
        payloads.append(payload)
        return {"choices": [_msg(content)]}

    return app, payloads


def make_client(app: FastAPI) -> LLMClient:
    transport = httpx.ASGITransport(app=app)
    return LLMClient(
        base_url="http://fake.local/v1",
        api_key="test-key",
        model="test-model",
        timeout=5,
        retries=0,
        http_client=httpx.AsyncClient(transport=transport),
    )


@pytest.fixture(autouse=True)
def configure_settings(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LLM_MODEL", "test-model", raising=False)
    monkeypatch.setattr(settings, "LLM_BASE_URL", "http://fake.local/v1", raising=False)
    monkeypatch.setattr(settings, "LLM_RESPONSE_FORMAT_MODE", "auto", raising=False)
    monkeypatch.setattr(settings, "LLM_ENABLE_THINKING", "auto", raising=False)
    monkeypatch.setattr(settings, "LLM_REASONING_EFFORT", "", raising=False)


async def test_malformed_json_counter_increments():
    app, _ = make_server(content="this is not JSON at all")
    client = make_client(app)
    start_usage_tracking()
    res = await client.chat_json("extraction", "sys", "user")
    usage = stop_usage_tracking()
    assert not res.ok and res.error
    assert usage["malformed_json"] == 1
    assert usage["tool_call_schema_failures"] == 0
    # a clean parse does not increment
    app2, _ = make_server(content='{"ok": true}')
    client2 = make_client(app2)
    start_usage_tracking()
    res2 = await client2.chat_json("extraction", "sys", "user")
    usage2 = stop_usage_tracking()
    assert res2.ok and usage2["malformed_json"] == 0


def test_tool_call_validation_rejects_bad_calls():
    # unknown tool
    assert agent.validate_tool_call("deploy_server", {"x": 1})
    # missing required arg
    assert agent.validate_tool_call("start_discovery", {"query": "мука"}) != []
    # confirmed must be a real boolean, not a string
    assert agent.validate_tool_call("start_discovery", {"query": "q", "confirmed": "yes"})
    # region must respect the enum
    assert agent.validate_tool_call("propose_discovery", {"query": "q", "region": "EU"})
    # valid calls produce no problems
    assert agent.validate_tool_call("search_suppliers", {"query": "мука", "limit": 5}) == []
    assert agent.validate_tool_call(
        "start_discovery", {"query": "мука", "region": "BY", "confirmed": True}
    ) == []
    # non-object args rejected
    assert agent.validate_tool_call("search_suppliers", "search for flour")


async def test_invalid_tool_call_not_executed_and_counted(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LLM_MODEL_AGENT", "", raising=False)
    monkeypatch.setattr(settings, "LLM_MODEL", "test-model", raising=False)

    class FakeClient:
        model = "test-model"

        async def probe_capabilities(self):
            return Capabilities(reachable=True, tools=True, json_object=True)

        async def chat(self, messages, model, task=None, temperature=0.2, tools=None,
                       tool_choice=None):
            if len(messages) == 2:  # first call: schema-invalid tool call
                return {
                    "tool_calls": [
                        {
                            "id": "c1",
                            "function": {
                                "name": "propose_discovery",
                                "arguments": json.dumps({"query": "мука", "region": "EU"}),
                            },
                        }
                    ],
                    "content": "",
                }
            return {"tool_calls": [], "content": "done"}

        async def chat_text(self, task, system, user, max_tokens=300):
            return "done"

    async def fail_exec(db, name, args, confirm, user_id):  # pragma: no cover
        raise AssertionError(f"invalid tool call was executed: {name} {args}")

    monkeypatch.setattr(agent, "_exec_tool", fail_exec)
    start_usage_tracking()
    res = await agent._run_native(
        object(), "где купить муку оптом?", {"q": "мука"}, False, "u1", client=FakeClient()
    )
    usage = stop_usage_tracking()
    assert usage["tool_call_schema_failures"] == 1
    assert res["tool_mode"] == "native"


async def test_response_format_and_template_kwargs_passthrough(monkeypatch):
    from app.core.config import settings

    # forced json_schema sends the schema + thinking kwargs on the wire
    app, payloads = make_server(content='{"ok": true}')
    client = make_client(app)
    monkeypatch.setattr(settings, "LLM_RESPONSE_FORMAT_MODE", "json_schema", raising=False)
    monkeypatch.setattr(settings, "LLM_ENABLE_THINKING", "false", raising=False)
    monkeypatch.setattr(settings, "LLM_REASONING_EFFORT", "off", raising=False)
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    res = await client.chat_json("extraction", "sys", "user", schema=schema)
    assert res.ok and res.mode == "json_schema"
    payload = payloads[-1]
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["response_format"]["json_schema"]["schema"] == schema
    assert payload["chat_template_kwargs"] == {"enable_thinking": False, "reasoning_effort": "off"}

    # mode "none" never sends response_format
    app2, payloads2 = make_server(content='{"ok": true}')
    client2 = make_client(app2)
    monkeypatch.setattr(settings, "LLM_RESPONSE_FORMAT_MODE", "none", raising=False)
    monkeypatch.setattr(settings, "LLM_ENABLE_THINKING", "auto", raising=False)
    monkeypatch.setattr(settings, "LLM_REASONING_EFFORT", "", raising=False)
    res2 = await client2.chat_json("extraction", "sys", "user")
    assert res2.ok and res2.mode == "plain"
    assert "response_format" not in payloads2[-1]
    assert "chat_template_kwargs" not in payloads2[-1]

    # auto (defaults) keeps the probe-decided behavior: json_object, no kwargs
    monkeypatch.setattr(settings, "LLM_RESPONSE_FORMAT_MODE", "auto", raising=False)
    app3, payloads3 = make_server(content='{"ok": true}')
    client3 = make_client(app3)
    res3 = await client3.chat_json("extraction", "sys", "user")
    assert res3.ok and res3.mode == "json_object"
    assert payloads3[-1]["response_format"] == {"type": "json_object"}
    assert "chat_template_kwargs" not in payloads3[-1]


async def test_forced_json_object_without_schema_degrades(monkeypatch):
    """json_schema mode without a schema falls back (same as auto behavior)."""
    from app.core.config import settings

    app, payloads = make_server(content='{"ok": true}')
    client = make_client(app)
    monkeypatch.setattr(settings, "LLM_RESPONSE_FORMAT_MODE", "json_schema", raising=False)
    res = await client.chat_json("extraction", "sys", "user")  # no schema passed
    assert res.ok and res.mode == "json_object"
    assert payloads[-1]["response_format"] == {"type": "json_object"}


def test_start_usage_tracking_shape():
    start_usage_tracking()
    usage = stop_usage_tracking()
    assert set(usage) >= {
        "calls",
        "tokens_in",
        "tokens_out",
        "errors",
        "malformed_json",
        "tool_call_schema_failures",
        "calls_by_task",
    }


async def test_per_task_thinking_override(monkeypatch):
    """Matrix split decision: thinking OFF for extraction, ON for agent."""
    from app.core.config import settings

    app, payloads = make_server(content='{"ok": true}')
    client = make_client(app)
    monkeypatch.setattr(settings, "LLM_ENABLE_THINKING", "false", raising=False)
    monkeypatch.setattr(settings, "LLM_ENABLE_THINKING_AGENT", "true", raising=False)
    await client.chat_json("extraction", "sys", "user")
    await client.chat([{"role": "user", "content": "hi"}], "test-model", task="agent")
    extraction_payload = payloads[-2]
    agent_payload = payloads[-1]
    assert extraction_payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert agent_payload["chat_template_kwargs"] == {"enable_thinking": True}
    # a task without an override inherits the global knob
    await client.chat([{"role": "user", "content": "hi"}], "test-model", task="rationale")
    assert payloads[-1]["chat_template_kwargs"] == {"enable_thinking": False}
    # no task = global knob
    await client.chat([{"role": "user", "content": "hi"}], "test-model")
    assert payloads[-1]["chat_template_kwargs"] == {"enable_thinking": False}


def test_json_result_fallback_mode_ok():
    """JSONResult fallback parse helper stays usable for agent fallback tests."""
    r = JSONResult(ok=True, data={"action": "answer"}, mode="json_object")
    assert r.ok and r.data["action"] == "answer"


def test_extraction_schemas_have_array_caps():
    """Grammar pressure makes the model transcribe EVERY contact; without
    maxItems caps, directory pages truncate at any sane max_tokens (live run
    c885c373: uladar.by/kontakti failed even at 6000 tokens). llama.cpp
    converts maxItems into a grammar-level count bound — the caps are
    load-bearing and must survive schema edits."""
    from app.ai.prompts import BATCH_EXTRACT_JSON_SCHEMA, SINGLE_EXTRACT_JSON_SCHEMA

    for schema in (SINGLE_EXTRACT_JSON_SCHEMA, BATCH_EXTRACT_JSON_SCHEMA):
        page = schema["properties"]["pages"]["items"] if "pages" in schema["properties"] else schema
        assert page["properties"]["contacts"].get("maxItems") == 25
        assert page["properties"]["locations"].get("maxItems") == 15
        assert page["properties"]["categories"].get("maxItems") == 25
        assert page["properties"]["certificates"].get("maxItems") == 10
