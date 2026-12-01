from __future__ import annotations
import json
from typing import Any
from openai import AsyncOpenAI
from app.core.config import settings

_client = AsyncOpenAI(
    api_key=settings.OPENROUTER_API_KEY or "missing",
    base_url=settings.OPENROUTER_BASE_URL,
    default_headers={
        "HTTP-Referer": settings.OPENROUTER_HTTP_REFERER,
        "X-Title": settings.OPENROUTER_APP_TITLE,
    },
)

async def chat_json(model: str, system: str, user: str, schema: dict[str, Any] | None = None) -> dict:
    if schema is None:
        response_format: dict[str, Any] = {"type": "json_object"}
    else:
        response_format = {
            "type": "json_schema",
            "json_schema": {"name": "response", "schema": schema, "strict": True},
        }
    resp = await _client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        response_format=response_format,
        temperature=0.1,
    )
    content = resp.choices[0].message.content or "{}"
    try:
        return json.loads(content)
    except json.JSONDecodeError:
        return {}

async def chat_text(model: str, system: str, user: str, max_tokens: int = 300) -> str:
    resp = await _client.chat.completions.create(
        model=model,
        messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=0.2,
        max_tokens=max_tokens,
    )
    return (resp.choices[0].message.content or "").strip()
