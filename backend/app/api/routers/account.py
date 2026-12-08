from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.resolver import (
    BYOConfigError,
    decrypt_key,
    encrypt_key,
    get_config,
    masked,
    month_tokens_used,
)
from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import User, UserLLMConfig
from app.db.session import get_db

router = APIRouter(prefix="/account", tags=["account"])


@router.get("/me")
async def me(user: User = Depends(get_current_user)) -> dict:
    return {"id": str(user.id), "email": user.email, "locale": user.locale, "role": user.role}


# ---- R4: bring-your-own LLM key ---------------------------------------------------


class LLMConfigIn(BaseModel):
    provider: str = "openai-compatible"
    base_url: str | None = None
    model: str | None = None
    # Empty/absent keeps the stored key (update path); the key itself is never
    # returned by any endpoint — only its last 4 characters.
    api_key: str | None = None
    monthly_token_budget: int | None = None


def _byo_guard() -> None:
    if not settings.BYO_LLM_ENABLED:
        raise HTTPException(status_code=403, detail="BYO LLM feature is disabled")
    if not settings.USER_SECRETS_KEY:
        raise HTTPException(
            status_code=409,
            detail="USER_SECRETS_KEY is not set on the server — BYO LLM keys are unavailable",
        )


def _is_local(base_url: str) -> bool:
    host = (urlsplit(base_url).hostname or "").lower()
    return host in {"localhost", "127.0.0.1", "::1"} or host.endswith(".local")


def _last4(config: UserLLMConfig) -> str | None:
    try:
        raw = decrypt_key(config.api_key_enc)
        return raw[-4:] if raw else None
    except BYOConfigError:
        return None  # USER_SECRETS_KEY changed; do not 500 the profile page


@router.get("/llm-config")
async def get_llm_config(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    _byo_guard()
    config = await get_config(db, user.id)
    used = await month_tokens_used(db, user.id)
    view = None
    key_last4 = None
    if config is not None:
        view = masked(config)
        key_last4 = _last4(config)
        view["key_last4"] = key_last4
    return {"config": view, "key_last4": key_last4, "month_tokens_used": used}


@router.put("/llm-config")
async def put_llm_config(
    body: LLMConfigIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    _byo_guard()
    config = await get_config(db, user.id)

    if body.base_url is not None and not body.base_url.startswith(("http://", "https://")):
        raise HTTPException(status_code=422, detail="base_url must be an http(s) URL")
    if body.model is not None and not body.model.strip():
        raise HTTPException(status_code=422, detail="model must not be empty")

    base_url = body.base_url or (config.base_url if config else None)
    if not base_url:
        raise HTTPException(status_code=422, detail="base_url is required")
    model = (body.model or (config.model if config else "")).strip()
    if not model:
        raise HTTPException(status_code=422, detail="model is required")

    # A new config on a remote endpoint always needs a key; local endpoints
    # (llama.cpp) may run keyless. On update, an empty key keeps the stored one.
    api_key = (body.api_key or "").strip()
    if config is not None and not api_key:
        enc = config.api_key_enc
    else:
        if config is None and not api_key and not _is_local(base_url):
            raise HTTPException(
                status_code=422, detail="api_key is required for non-local endpoints"
            )
        enc = encrypt_key(api_key)

    if config is None:
        config = UserLLMConfig(user_id=user.id)
        db.add(config)
    config.provider = body.provider
    config.base_url = base_url
    config.model = model
    config.api_key_enc = enc
    config.monthly_token_budget = body.monthly_token_budget
    await db.commit()
    await db.refresh(config)

    view = masked(config)
    view["key_last4"] = _last4(config)
    used = await month_tokens_used(db, user.id)
    return {"config": view, "key_last4": view["key_last4"], "month_tokens_used": used}


@router.delete("/llm-config")
async def delete_llm_config(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    _byo_guard()
    config = await get_config(db, user.id)
    if config is not None:
        await db.delete(config)
        await db.commit()
    return {"ok": True}
