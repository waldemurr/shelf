"""Contract tests against a fake OpenAI-compatible Chat Completions server."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.ai.client import (
    LLMAuthError,
    LLMClient,
    LLMMalformedResponseError,
    LLMServerError,
)


def _msg(content: str = "ok", tool_calls: list | None = None) -> dict:
    m: dict = {"role": "assistant", "content": content}
    if tool_calls is not None:
        m["tool_calls"] = tool_calls
        m["content"] = None
    return {"id": "c1", "object": "chat.completion", "message": m}


def make_server(
    *,
    json_ok: bool = True,
    schema_ok: bool = True,
    tools_ok: bool = True,
    fail_auth: bool = False,
    fail_times: int = 0,
    body: dict | None = None,
    malformed: bool = False,
):
    app = FastAPI()
    state = {"requests": 0}

    @app.post("/v1/chat/completions")
    async def completions(req: Request):
        state["requests"] += 1
        if fail_auth:
            return JSONResponse(status_code=401, content={"error": "bad key"})
        payload = await req.json()
        if state["requests"] <= fail_times and payload.get("response_format") is None:
            return JSONResponse(status_code=500, content={"error": "boom"})
        if malformed:
            return Response(content=b"not json at all", media_type="text/plain")
        rf = payload.get("response_format") or {}
        kind = rf.get("type")
        if kind == "json_object" and not json_ok:
            return httpx.Response(400, json={"error": {"message": "response_format unsupported"}})
        if kind == "json_schema" and not schema_ok:
            return httpx.Response(400, json={"error": {"message": "json_schema unsupported"}})
        if "tools" in payload and not tools_ok:
            return httpx.Response(400, json={"error": {"message": "tools unsupported"}})
        content = "ok"
        if kind in ("json_object", "json_schema"):
            content = '{"is_supplier_page": true, "confidence": 0.9}'
        if body is not None and not payload.get("tools"):
            return body
        return {"choices": [_msg(content)]}

    return app, state


def make_client(app: FastAPI, **kw) -> LLMClient:
    transport = httpx.ASGITransport(app=app)
    return LLMClient(
        base_url="http://fake.local/v1",
        api_key="test-key",
        model="test-model",
        timeout=5,
        retries=kw.pop("retries", 0),
        http_client=httpx.AsyncClient(transport=transport),
    )


@pytest.fixture(autouse=True)
def configure_settings(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LLM_MODEL", "test-model", raising=False)
    monkeypatch.setattr(settings, "LLM_BASE_URL", "http://fake.local/v1", raising=False)
    monkeypatch.setattr(settings, "LLM_SUPPORTS_TOOLS", "auto", raising=False)
    monkeypatch.setattr(settings, "LLM_SUPPORTS_JSON_SCHEMA", "auto", raising=False)


async def test_plain_chat():
    app, _ = make_server(body={"choices": [_msg("hello there")]})
    client = make_client(app)
    msg = await client.chat([{"role": "user", "content": "hi"}], "test-model")
    assert msg["content"] == "hello there"


async def test_json_object_mode():
    app, _ = make_server()
    client = make_client(app)
    res = await client.chat_json("agent", "sys", "user")
    assert res.ok and res.data["is_supplier_page"] is True and res.mode == "json_object"


async def test_json_schema_then_fallback_to_json_object():
    app, state = make_server(schema_ok=False)
    client = make_client(app)
    res = await client.chat_json(
        "agent", "sys", "user", schema={"type": "object", "properties": {}}
    )
    assert res.ok and res.mode == "json_object"
    kinds = []
    # the successful json call used json_object after the schema 400
    assert state["requests"] >= 2


async def test_no_json_support_plain_mode_unparseable():
    app, _ = make_server(json_ok=False, schema_ok=False)
    client = make_client(app)
    res = await client.chat_json("agent", "sys", "user")
    # server echoes non-JSON -> tolerant extractor returns typed error, no crash
    assert not res.ok and res.mode == "plain" and res.error


async def test_tools_supported_probe():
    app, _ = make_server(tools_ok=True)
    client = make_client(app)
    caps = await client.probe_capabilities()
    assert caps.reachable and caps.tools and caps.json_object


async def test_tools_unsupported_probe():
    app, _ = make_server(tools_ok=False)
    client = make_client(app)
    caps = await client.probe_capabilities()
    assert caps.reachable and not caps.tools


async def test_probe_cached():
    app, state = make_server()
    client = make_client(app)
    n0 = state["requests"]
    await client.probe_capabilities()
    n1 = state["requests"]
    await client.probe_capabilities()
    assert state["requests"] == n1  # second probe served from cache
    assert n1 > n0


async def test_manual_override_skips_probe(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "LLM_SUPPORTS_TOOLS", "false", raising=False)
    monkeypatch.setattr(settings, "LLM_SUPPORTS_JSON_SCHEMA", "true", raising=False)
    app, state = make_server(tools_ok=False, schema_ok=False)
    client = make_client(app)
    caps = await client.probe_capabilities()
    assert caps.tools is False and caps.json_schema is True


async def test_auth_error_not_retried():
    app, state = make_server(fail_auth=True)
    client = make_client(app, retries=3)
    with pytest.raises(LLMAuthError):
        await client.chat([{"role": "user", "content": "hi"}], "test-model")
    assert state["requests"] == 1  # no retries on auth


async def test_server_error_retried_then_success():
    app, state = make_server(fail_times=1)
    client = make_client(app, retries=2)
    msg = await client.chat([{"role": "user", "content": "hi"}], "test-model")
    assert msg["content"] == "ok"
    assert state["requests"] == 2


async def test_server_error_exhausts_retries():
    app, _ = make_server(fail_times=5)
    client = make_client(app, retries=1)
    with pytest.raises(LLMServerError):
        await client.chat([{"role": "user", "content": "hi"}], "test-model")


async def test_malformed_body():
    app, _ = make_server(malformed=True)
    client = make_client(app)
    with pytest.raises(LLMMalformedResponseError):
        await client.chat([{"role": "user", "content": "hi"}], "test-model")


async def test_missing_response_shape():
    app, _ = make_server(body={"choices": []})
    client = make_client(app)
    with pytest.raises(LLMMalformedResponseError):
        await client.chat([{"role": "user", "content": "hi"}], "test-model")
