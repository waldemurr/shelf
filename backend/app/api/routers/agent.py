from __future__ import annotations
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai import openrouter
from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import User
from app.db.session import get_db

router = APIRouter(prefix="/agent", tags=["agent"])


class AgentAskIn(BaseModel):
    query: str


@router.post("/ask")
async def ask(
    body: AgentAskIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    answer = await openrouter.chat_text(
        settings.OPENROUTER_MODEL_AGENT,
        "You are a food-supplier discovery assistant. Answer concisely.",
        body.query,
    )
    return {"answer": answer}
