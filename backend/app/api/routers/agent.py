from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.agent import run_agent
from app.ai.client import LLMError
from app.api.deps import get_current_user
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
    try:
        return await run_agent(db, body.query)
    except LLMError as e:
        raise HTTPException(status_code=502, detail=str(e)) from e
