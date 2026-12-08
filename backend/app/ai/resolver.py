"""R4: bring-your-own LLM key.

A user-owned run (started via the agent or /discover by that user) resolves to
that user's encrypted config; scheduled source crawls always use the system
key. The provider abstraction is untouched — the resolver just constructs
another LLMClient with different credentials/base_url/model, or returns the
system singleton.
"""

from __future__ import annotations

import logging
import uuid
from datetime import UTC, datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import LLMClient, llm
from app.core.config import settings
from app.db.models import DiscoveryRun, UserLLMConfig

logger = logging.getLogger(__name__)


class BYODisabled(Exception):
    """USER_SECRETS_KEY unset or BYO_LLM_ENABLED=false."""


class BYOConfigError(Exception):
    """Config exists but cannot be decrypted/used (wrong key, bad data)."""


class BYOBudgetExceeded(Exception):
    """monthly_token_budget exhausted for this calendar month."""


# ---- encryption ----------------------------------------------------------------

_fernet: Fernet | None = None


def _get_fernet() -> Fernet:
    global _fernet
    if not settings.BYO_LLM_ENABLED:
        raise BYODisabled("BYO_LLM_ENABLED is false")
    if not settings.USER_SECRETS_KEY:
        raise BYODisabled("USER_SECRETS_KEY is not set (BYO LLM feature disabled)")
    if _fernet is None:
        _fernet = Fernet(settings.USER_SECRETS_KEY.encode())
    return _fernet


def encrypt_key(raw: str) -> bytes:
    return _get_fernet().encrypt(raw.encode())


def decrypt_key(enc: bytes) -> str:
    try:
        return _get_fernet().decrypt(enc).decode()
    except InvalidToken as e:
        raise BYOConfigError(
            "cannot decrypt the stored LLM key: USER_SECRETS_KEY changed or is wrong"
        ) from e


def masked(config: UserLLMConfig) -> dict:
    """API-safe view: never the key itself."""
    return {
        "id": str(config.id),
        "provider": config.provider,
        "base_url": config.base_url,
        "model": config.model,
        "is_default": config.is_default,
        "monthly_token_budget": config.monthly_token_budget,
        "created_at": config.created_at.isoformat() if config.created_at else None,
        "last_used_at": config.last_used_at.isoformat() if config.last_used_at else None,
    }


# ---- resolution ----------------------------------------------------------------


async def get_config(db: AsyncSession, user_id: uuid.UUID | str | None) -> UserLLMConfig | None:
    if user_id is None:
        return None
    return (
        (await db.execute(select(UserLLMConfig).where(UserLLMConfig.user_id == user_id)))
        .scalars()
        .first()
    )


async def month_tokens_used(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Token spend attributed to this user's runs in the current calendar month."""
    month_start = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    runs = (
        (
            await db.execute(
                select(DiscoveryRun).where(
                    DiscoveryRun.user_id == user_id,
                    DiscoveryRun.started_at >= month_start,
                )
            )
        )
        .scalars()
        .all()
    )
    total = 0
    for r in runs:
        stats = r.stats or {}
        for key in ("llm", "llm_enrich"):
            u = stats.get(key) or {}
            total += int(u.get("tokens_in") or 0) + int(u.get("tokens_out") or 0)
    return total


async def resolve_client(
    db: AsyncSession, user_id: uuid.UUID | str | None, *, task: str = "agent"
) -> tuple[LLMClient, UserLLMConfig | None]:
    """LLMClient for this call: the user's config when one exists (and the
    budget allows), else the system client. (client, config-or-None).

    task='agent' falls back to the system key with a warning when the budget is
    exhausted; pipeline tasks ('discovery'/'extraction') raise BYOBudgetExceeded
    so the run fails loudly instead of silently burning the system key.
    """
    config = await get_config(db, user_id)
    if config is None:
        return llm, None

    if config.monthly_token_budget:
        used = await month_tokens_used(db, uuid.UUID(str(user_id)))
        if used >= config.monthly_token_budget:
            if task == "agent":
                logger.warning(
                    "byo: user %s exceeded token budget (%d/%d); agent falls back to system key",
                    user_id,
                    used,
                    config.monthly_token_budget,
                )
                return llm, config  # caller surfaces the warning; config presence = BYO attempted
            raise BYOBudgetExceeded(
                f"monthly token budget exceeded ({used}/{config.monthly_token_budget})"
            )

    client = LLMClient(
        base_url=config.base_url,
        api_key=decrypt_key(config.api_key_enc),
        model=config.model,
    )
    return client, config


async def touch_last_used(db: AsyncSession, config: UserLLMConfig) -> None:
    config.last_used_at = datetime.now(UTC)
    await db.commit()


def system_window() -> str:
    """Human hint for the UI about which runs use which key."""
    return (
        "user-owned runs (agent /discover) use your key; "
        "scheduled source crawls always use the system key"
    )
