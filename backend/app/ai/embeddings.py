"""Embedder client for hybrid semantic search (Q-016).

Contract mirrors app.ai.client: an OpenAI-compatible endpoint described by a
base URL + optional API key + model name (the local stack serves bge-m3 Q8_0
via llama.cpp, 1024 dims, no key). Batches texts into /v1/embeddings calls,
retries transient failures with backoff, and raises TYPED errors only —
callers (search service, pipeline hook, backfill) degrade to the lexical path
on any of them; the embedder must never turn into a user-facing 500.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)


# ---- typed errors ------------------------------------------------------------


class EmbedderError(RuntimeError):
    """Base class for runtime embedder failures."""


class EmbedderConfigError(EmbedderError):
    """Configuration is missing/contradictory — a degrade condition (search
    falls back to lexical), not a crash."""


class EmbedderAuthError(EmbedderError):
    """401/403 — never retried."""


class EmbedderRateLimitError(EmbedderError):
    """429 — retried with backoff."""


class EmbedderServerError(EmbedderError):
    """5xx — retried with backoff."""


class EmbedderTimeoutError(EmbedderError):
    """Request timed out — retried with backoff."""


class EmbedderMalformedResponseError(EmbedderError):
    """Response shape wrong or dimension mismatch with EMBEDDER_DIM."""


class EmbeddingsClient:
    """Single async client for the whole app (mirrors LLMClient)."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        dim: int | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        batch_size: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (
            base_url if base_url is not None else settings.EMBEDDER_BASE_URL
        ).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.EMBEDDER_API_KEY
        self.model = model if model is not None else settings.EMBEDDER_MODEL
        self.dim = dim if dim is not None else settings.EMBEDDER_DIM
        self.timeout = timeout if timeout is not None else settings.EMBEDDER_TIMEOUT_SECONDS
        self.retries = retries if retries is not None else settings.EMBEDDER_MAX_RETRIES
        self.batch_size = batch_size if batch_size is not None else settings.EMBEDDER_BATCH_SIZE
        self._http = http_client

    # -- transport -----------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=10.0),
            )
        return self._http

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _post(self, texts: list[str]) -> list[list[float]]:
        """POST /embeddings with retries for transient failures only."""
        if not self.base_url:
            raise EmbedderConfigError(
                "EMBEDDER_BASE_URL is not set. Point it at any OpenAI-compatible "
                "embeddings endpoint, e.g. http://host.docker.internal:8007/v1"
            )
        if not self.model:
            raise EmbedderConfigError("EMBEDDER_MODEL is not set.")
        url = f"{self.base_url}/embeddings"
        payload: dict[str, Any] = {"input": texts, "model": self.model}
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = await self._client().post(url, json=payload, headers=self._headers())
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_err = EmbedderTimeoutError(
                    f"embedder request failed: {type(e).__name__}: {e}"
                )
            else:
                if resp.status_code in (401, 403):
                    raise EmbedderAuthError(
                        f"embedder rejected credentials ({resp.status_code}). "
                        "Check EMBEDDER_API_KEY."
                    )
                if resp.status_code == 429:
                    last_err = EmbedderRateLimitError(
                        f"embedder rate limited (429): {resp.text[:200]}"
                    )
                elif resp.status_code >= 500:
                    last_err = EmbedderServerError(
                        f"embedder server error {resp.status_code}: {resp.text[:200]}"
                    )
                elif resp.status_code >= 400:
                    raise EmbedderError(
                        f"embedder request rejected {resp.status_code}: {resp.text[:300]}"
                    )
                else:
                    try:
                        data = resp.json()
                    except ValueError as e:
                        raise EmbedderMalformedResponseError(
                            f"embedder returned non-JSON body: {e}"
                        ) from e
                    return self._vectors(data, len(texts))
            if attempt < self.retries:
                await asyncio.sleep(0.5 * (2**attempt))
        assert last_err is not None
        raise last_err

    def _vectors(self, data: dict[str, Any], expected: int) -> list[list[float]]:
        """Shape + dimension check; a mismatch is a typed error, not garbage in
        the database."""
        try:
            items = sorted(data["data"], key=lambda d: d.get("index") or 0)
            vectors = [item["embedding"] for item in items]
        except (KeyError, IndexError, TypeError) as e:
            raise EmbedderMalformedResponseError(f"unexpected embedder shape: {data!r}") from e
        if len(vectors) != expected:
            raise EmbedderMalformedResponseError(
                f"embedder returned {len(vectors)} vectors for {expected} inputs"
            )
        for v in vectors:
            if len(v) != self.dim:
                raise EmbedderMalformedResponseError(
                    f"embedder returned dim {len(v)}, expected EMBEDDER_DIM={self.dim}"
                )
        return vectors

    # -- public API ------------------------------------------------------------

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """Embed a list of texts; batched by EMBEDDER_BATCH_SIZE, order kept."""
        texts = [str(t) for t in texts]
        if not texts:
            return []
        out: list[list[float]] = []
        for i in range(0, len(texts), self.batch_size):
            out.extend(await self._post(texts[i : i + self.batch_size]))
        return out

    async def embed_one(self, text: str) -> list[float]:
        return (await self.embed([text]))[0]


embedder = EmbeddingsClient()
