from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import DeepEnrichRateLimited, DiscoveryRateLimited, run_agent
from app.ai.client import LLMError, llm
from app.ai.resolver import BYOBudgetExceeded, month_tokens_used, resolve_client, touch_last_used
from app.api.deps import get_current_user
from app.api.routers.agent_history import last_pending_proposal, load_history, persist_exchange
from app.core.config import settings
from app.db.models import User
from app.db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent", tags=["agent"])


class AgentAskIn(BaseModel):
    query: str
    # Explicit frontend confirmation of a proposed discovery run. Without it,
    # start_discovery always refuses (two-step consent).
    confirm_discovery: bool = False
    # R8: append the exchange to a persisted conversation; when absent a new
    # session is created automatically (title = this query, truncated).
    session_id: UUID | None = None


@router.post("/ask")
async def ask(
    body: AgentAskIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    # R4: a user with a stored LLM config runs the agent on their own key;
    # a config whose budget is exhausted falls back to the system key and the
    # response carries a warning so the UI can show it.
    byo_warning: str | None = None
    # R10: a broken user-owned config (undecryptable key, bad base_url) must
    # not 500 the ask — warn and use the system client. Only for agent calls:
    # discovery/enrichment keep failing loudly (they surface run errors).
    try:
        client, config = await resolve_client(db, user.id, task="agent")
    except Exception as e:
        logger.warning(
            "byo: resolve failed for user %s (%s: %s); agent falls back to the system client",
            user.id,
            type(e).__name__,
            e,
        )
        client, config = llm, None
    if config is not None:
        await touch_last_used(db, config)
        if config.monthly_token_budget:
            used = await month_tokens_used(db, user.id)
            if used >= config.monthly_token_budget:
                byo_warning = (
                    f"Месячный лимит токенов исчерпан ({used}/{config.monthly_token_budget}). "
                    "Агент работает на системном ключе."
                )
    # Q-015: conversation memory. With a session_id, the recent turns are
    # replayed into the LLM context and a bare confirm_discovery=true is
    # resolved against the proposal persisted in that session. A history
    # hiccup degrades to no history — the ask itself must never 500 (R10).
    history: list[dict[str, str]] = []
    proposal: dict | None = None
    if body.session_id is not None:
        try:
            history = await load_history(db, user.id, body.session_id)
            if body.confirm_discovery:
                proposal = await last_pending_proposal(db, body.session_id)
        except Exception as e:
            logger.warning("agent: failed to load history for session %s: %s", body.session_id, e)
            history, proposal = [], None
    try:
        result = await run_agent(
            db, body.query, confirm_discovery=body.confirm_discovery, user_id=str(user.id),
            client=client, history=history, proposal=proposal, user_role=user.role,
        )
    except DiscoveryRateLimited as e:
        raise HTTPException(
            status_code=429,
            detail={
                "message": f"Один запуск поиска в {settings.AGENT_DISCOVER_COOLDOWN_SECONDS}с. "
                f"Повторите через {e.retry_after}с.",
                "retry_after_seconds": e.retry_after,
            },
        ) from e
    except DeepEnrichRateLimited as e:
        raise HTTPException(
            status_code=429,
            detail={
                "message": f"Дообогащение этого поставщика уже запускалось недавно. "
                f"Повторите через {e.retry_after}с.",
                "retry_after_seconds": e.retry_after,
            },
        ) from e
    except LLMError as e:  # defensive: run_agent degrades internally (R10)
        raise HTTPException(status_code=502, detail=str(e)) from e
    except BYOBudgetExceeded as e:  # defensive: resolve_client pre-checks
        raise HTTPException(status_code=402, detail=str(e)) from e
    if byo_warning:
        result["byo_warning"] = byo_warning
    # R8: persist the exchange. Runs AFTER byo_warning so the stored contract is
    # clean; the response contract itself stays unified + session_id.
    try:
        session = await persist_exchange(db, user.id, body.session_id, body.query, result)
        result["session_id"] = str(session.id)
    except HTTPException:
        raise  # ownership violation: a client error, not a storage hiccup
    except Exception as e:  # a history failure must never break the ask itself
        logger.warning("agent: failed to persist exchange: %s", e)
    return result
