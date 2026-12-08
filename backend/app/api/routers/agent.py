from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import DiscoveryRateLimited, run_agent
from app.ai.client import LLMError
from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import User
from app.db.session import get_db

router = APIRouter(prefix="/agent", tags=["agent"])


class AgentAskIn(BaseModel):
    query: str
    # Explicit frontend confirmation of a proposed discovery run. Without it,
    # start_discovery always refuses (two-step consent).
    confirm_discovery: bool = False


@router.post("/ask")
async def ask(
    body: AgentAskIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    try:
        return await run_agent(
            db, body.query, confirm_discovery=body.confirm_discovery, user_id=str(user.id)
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
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
