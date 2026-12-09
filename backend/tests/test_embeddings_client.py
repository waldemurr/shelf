"""Q-016: the embeddings client — batching, dimension validation, typed
errors, retries. Same fake-endpoint pattern as test_llm_client.py."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from app.ai.embeddings import (
    EmbedderAuthError,
    EmbedderConfigError,
    EmbedderError,
    EmbedderMalformedResponseError,
    EmbedderServerError,
    EmbedderTimeoutError,
    EmbeddingsClient,
)

DIM = 8  # small dimension; the client validates against its configured dim


def _vec(seed: float) -> list[float]:
    return [seed] * DIM


def make_app(*, fail_times: int = 0, status: int = 500, wrong_dim: bool = False,
             short_count: bool = False, malformed: bool = False) -> tuple[FastAPI, dict]:
    app = FastAPI()
    state = {"requests": 0, "inputs": []}

    @app.post("/v1/embeddings")
    async def embeddings(req: Request):
        state["requests"] += 1
        payload = await req.json()
        state["inputs"].append(payload.get("input"))
        if state["requests"] <= fail_times:
            return JSONResponse(status_code=status, content={"error": "boom"})
        if malformed:
            return Response(status_code=200, content=b"not json", media_type="text/plain")
        n = len(payload.get("input") or [])
        count = max(n - 1, 0) if short_count else n
        dim = DIM - 1 if wrong_dim else DIM
        return {
            "data": [
                {"index": i, "embedding": [float(i)] * dim}
                for i in range(count)
            ],
            "model": payload.get("model"),
            "usage": {"prompt_tokens": 1, "total_tokens": 1},
        }

    return app, state


def make_client(app: FastAPI, **kw) -> EmbeddingsClient:
    transport = httpx.ASGITransport(app=app)
    return EmbeddingsClient(
        base_url=kw.pop("base_url", "http://fake.local/v1"),
        model=kw.pop("model", "test-embedder"),
        dim=kw.pop("dim", DIM),
        timeout=5,
        retries=kw.pop("retries", 0),
        batch_size=kw.pop("batch_size", 64),
        http_client=httpx.AsyncClient(transport=transport),
        **kw,
    )


async def test_config_error_is_typed_and_degradable():
    """No base URL / model -> EmbedderConfigError inside the EmbedderError
    family, so callers catch ONE base class to degrade (Q-016 contract)."""
    client = EmbeddingsClient(base_url="", model="m", dim=DIM)
    with pytest.raises(EmbedderError):
        await client.embed(["x"])
    client2 = EmbeddingsClient(base_url="http://x/v1", model="", dim=DIM)
    with pytest.raises(EmbedderConfigError):
        await client2.embed(["x"])


async def test_embed_returns_vectors_in_order():
    app, state = make_app()
    client = make_client(app)
    out = await client.embed(["мука", "сахар", "торты"])
    assert len(out) == 3
    assert out[0] == _vec(0.0) and out[2] == _vec(2.0)
    assert state["inputs"] == [["мука", "сахар", "торты"]]  # one batched call


async def test_embed_batches_by_batch_size():
    app, state = make_app()
    client = make_client(app, batch_size=2)
    out = await client.embed(["a", "b", "c", "d", "e"])
    assert len(out) == 5
    assert len(state["inputs"]) == 3  # 2 + 2 + 1


async def test_embed_empty_list_no_call():
    app, state = make_app()
    client = make_client(app)
    assert await client.embed([]) == []
    assert state["requests"] == 0


async def test_wrong_dimension_is_typed_error():
    """A dim mismatch (e.g. the operator swapped EMBEDDER_DIM) must never
    silently poison the vector column."""
    app, _ = make_app(wrong_dim=True)
    client = make_client(app)
    with pytest.raises(EmbedderMalformedResponseError, match="dim"):
        await client.embed(["x"])


async def test_short_vector_count_is_typed_error():
    app, _ = make_app(short_count=True)
    client = make_client(app)
    with pytest.raises(EmbedderMalformedResponseError, match="vectors for"):
        await client.embed(["x", "y"])


async def test_malformed_body_is_typed_error():
    app, _ = make_app(malformed=True)
    client = make_client(app)
    with pytest.raises(EmbedderMalformedResponseError):
        await client.embed(["x"])


async def test_server_error_retries_then_succeeds():
    app, state = make_app(fail_times=2, status=503)
    client = make_client(app, retries=2)
    out = await client.embed(["x"])
    assert len(out) == 1
    assert state["requests"] == 3  # two 503s, then success


async def test_server_error_exhausts_retries():
    app, _ = make_app(fail_times=99, status=500)
    client = make_client(app, retries=1)
    with pytest.raises(EmbedderServerError):
        await client.embed(["x"])


async def test_auth_error_never_retried():
    app = FastAPI()
    state = {"requests": 0}

    @app.post("/v1/embeddings")
    async def embeddings(req: Request):
        state["requests"] += 1
        return JSONResponse(status_code=401, content={"error": "bad key"})

    client = make_client(app, retries=3)
    with pytest.raises(EmbedderAuthError):
        await client.embed(["x"])
    assert state["requests"] == 1  # 401 is not transient


async def test_timeout_maps_to_typed_error(monkeypatch):
    class Boom:
        async def post(self, *a, **kw):
            raise httpx.ConnectTimeout("timeout")

    app, _ = make_app()
    client = make_client(app)
    client._http = Boom()
    with pytest.raises(EmbedderTimeoutError):
        await client.embed(["x"])


async def test_embed_request_payload_shape():
    """OpenAI wire format: input array + model; no provider-specific extras."""
    captured: dict = {}

    app = FastAPI()

    @app.post("/v1/embeddings")
    async def embeddings(req: Request):
        captured["payload"] = await req.json()
        texts = captured["payload"]["input"]
        return {"data": [
            {"index": i, "embedding": _vec(float(i))} for i in range(len(texts))
        ]}

    client = make_client(app)
    out = await client.embed(["проверка"])
    assert len(out) == 1
    assert captured["payload"] == {"input": ["проверка"], "model": "test-embedder"}
