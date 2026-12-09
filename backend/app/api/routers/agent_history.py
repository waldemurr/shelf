"""R8: agent conversation persistence — folders, sessions, messages.

Ownership on every endpoint: user_id comes from the JWT. A resource that does
not exist is 404; one that exists but belongs to another user is 403 (the spec
requires distinguishable cross-user denials).

Deleting a folder REPERTS its sessions to root (agent_sessions.folder_id is
ON DELETE SET NULL) — conversations are never cascade-deleted with a folder.
Deleting a session cascades its messages.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.core.config import settings
from app.db.models import AgentFolder, AgentMessage, AgentSession, User
from app.db.session import get_db

router = APIRouter(prefix="/agent", tags=["agent-history"])

MAX_TITLE = 256


def _now() -> datetime:
    return datetime.now(UTC)


# ---- ownership helpers ----------------------------------------------------------


async def _owned_folder(db: AsyncSession, folder_id: uuid.UUID, user: User) -> AgentFolder:
    folder = await db.get(AgentFolder, folder_id)
    if folder is None:
        raise HTTPException(404, "folder not found")
    if folder.user_id != user.id:
        raise HTTPException(403, "not your folder")
    return folder


async def _owned_session(db: AsyncSession, session_id: uuid.UUID, user: User) -> AgentSession:
    session = await db.get(AgentSession, session_id)
    if session is None:
        raise HTTPException(404, "session not found")
    if session.user_id != user.id:
        raise HTTPException(403, "not your session")
    return session


# ---- serializers ----------------------------------------------------------------


def _folder_out(f: AgentFolder) -> dict[str, Any]:
    return {
        "id": str(f.id),
        "name": f.name,
        "position": f.position,
        "created_at": f.created_at.isoformat() if f.created_at else None,
    }


def _session_out(s: AgentSession) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "folder_id": str(s.folder_id) if s.folder_id else None,
        "title": s.title,
        "position": s.position,
        "created_at": s.created_at.isoformat() if s.created_at else None,
        "last_message_at": s.last_message_at.isoformat() if s.last_message_at else None,
    }


def _message_out(m: AgentMessage) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "role": m.role,
        "content": m.content,
        "action": m.action,
        "result_ref": m.result_ref,
        "tool_mode": m.tool_mode,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


async def _next_position(db: AsyncSession, model, user_id: uuid.UUID) -> int:
    return (
        await db.execute(
            select(func.coalesce(func.max(model.position), -1)).where(model.user_id == user_id)
        )
    ).scalar_one() + 1


# ---- request bodies ---------------------------------------------------------------


class FolderIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class FolderPatch(BaseModel):
    name: str = Field(min_length=1, max_length=128)


class SessionIn(BaseModel):
    folder_id: uuid.UUID | None = None
    title: str = Field(default="", max_length=MAX_TITLE)


class SessionPatch(BaseModel):
    title: str = Field(min_length=1, max_length=MAX_TITLE)


class ReorderIn(BaseModel):
    ordered_ids: list[uuid.UUID] = Field(min_length=1)


class MoveIn(BaseModel):
    folder_id: uuid.UUID | None = None


# ---- folders --------------------------------------------------------------------


@router.get("/folders")
async def list_folders(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> list[dict]:
    rows = (
        (
            await db.execute(
                select(AgentFolder)
                .where(AgentFolder.user_id == user.id)
                .order_by(AgentFolder.position, AgentFolder.created_at)
            )
        )
        .scalars()
        .all()
    )
    return [_folder_out(f) for f in rows]


@router.post("/folders")
async def create_folder(
    body: FolderIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    folder = AgentFolder(
        user_id=user.id, name=body.name, position=await _next_position(db, AgentFolder, user.id)
    )
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    return _folder_out(folder)


@router.patch("/folders/{folder_id}")
async def rename_folder(
    folder_id: uuid.UUID,
    body: FolderPatch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    folder = await _owned_folder(db, folder_id, user)
    folder.name = body.name
    folder.updated_at = _now()
    await db.commit()
    return _folder_out(folder)


@router.delete("/folders/{folder_id}")
async def delete_folder(
    folder_id: uuid.UUID, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    folder = await _owned_folder(db, folder_id, user)
    # sessions reparent to root via agent_sessions.folder_id ON DELETE SET NULL;
    # their messages are untouched (documented R8 decision: reparent, not cascade).
    await db.delete(folder)
    await db.commit()
    return {"ok": True}


@router.post("/folders/{folder_id}/reorder")
async def reorder_folders(
    folder_id: uuid.UUID,
    body: ReorderIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    """Persist a new ordering (the folder in the path must be one of the ids)."""
    await _owned_folder(db, folder_id, user)
    for pos, fid in enumerate(body.ordered_ids):
        folder = await _owned_folder(db, fid, user)
        folder.position = pos
    await db.commit()
    return {"ok": True}


# ---- sessions --------------------------------------------------------------------


@router.get("/sessions")
async def list_sessions(
    db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> list[dict]:
    rows = (
        (
            await db.execute(
                select(AgentSession)
                .where(AgentSession.user_id == user.id)
                .order_by(AgentSession.position, AgentSession.last_message_at.desc())
            )
        )
        .scalars()
        .all()
    )
    return [_session_out(s) for s in rows]


@router.post("/sessions")
async def create_session(
    body: SessionIn, db: AsyncSession = Depends(get_db), user: User = Depends(get_current_user)
) -> dict:
    if body.folder_id is not None:
        await _owned_folder(db, body.folder_id, user)
    session = AgentSession(
        user_id=user.id,
        folder_id=body.folder_id,
        title=body.title,
        position=await _next_position(db, AgentSession, user.id),
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return _session_out(session)


@router.patch("/sessions/{session_id}")
async def rename_session(
    session_id: uuid.UUID,
    body: SessionPatch,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    session = await _owned_session(db, session_id, user)
    session.title = body.title
    await db.commit()
    return _session_out(session)


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    session = await _owned_session(db, session_id, user)
    await db.delete(session)  # messages cascade (ON DELETE CASCADE)
    await db.commit()
    return {"ok": True}


@router.post("/sessions/{session_id}/reorder")
async def reorder_sessions(
    session_id: uuid.UUID,
    body: ReorderIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    await _owned_session(db, session_id, user)
    for pos, sid in enumerate(body.ordered_ids):
        session = await _owned_session(db, sid, user)
        session.position = pos
    await db.commit()
    return {"ok": True}


@router.post("/sessions/{session_id}/move")
async def move_session(
    session_id: uuid.UUID,
    body: MoveIn,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> dict:
    session = await _owned_session(db, session_id, user)
    if body.folder_id is not None:
        await _owned_folder(db, body.folder_id, user)
    session.folder_id = body.folder_id
    await db.commit()
    return _session_out(session)


@router.get("/sessions/{session_id}/messages")
async def list_messages(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_user),
) -> list[dict]:
    await _owned_session(db, session_id, user)
    rows = (
        (
            await db.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == session_id)
                .order_by(AgentMessage.seq)
            )
        )
        .scalars()
        .all()
    )
    return [_message_out(m) for m in rows]


# ---- persistence from /agent/ask --------------------------------------------------


def contract_display_text(contract: dict[str, Any]) -> str:
    """Backend mirror of the frontend `responseText` (frontend/src/pages/Ask.tsx):
    the unified contract -> short user-facing text. Used to project persisted
    assistant messages (stored verbatim as contract JSON) into compact chat
    history for the LLM (Q-015) — never raw tool JSON."""
    action = contract.get("action")
    result = contract.get("result")
    result = result if isinstance(result, dict) else {}
    rationale = str(contract.get("rationale") or "")
    if action == "propose_discovery":
        region = result.get("region")
        return (
            f"{rationale}\n\nЗапустить поиск новых поставщиков"
            f"{f' ({region})' if region else ''}? Подтвердите, и я начну."
        )
    if action == "start_discovery":
        run_id = result.get("run_id")
        if run_id:
            return (
                f"Поиск запущен (run_id {run_id}). "
                "Проверить статус можно на странице «Найти новых»."
            )
        # mirrors Ask.tsx: no run_id -> falls through to the default rendering
    if action == "get_discovery_status":
        return (
            f"Статус поиска: {result.get('status') or '?'}, "
            f"новых источников: {result.get('sources_new') or 0}, "
            f"уже в базе: {result.get('sources_existing') or 0}."
        )
    if action == "search":
        count = result.get("count")
        if count:
            return f"Найдено поставщиков в базе: {count}. {rationale}"
        return f"В базе меньше {count or 0} подходящих поставщиков. {rationale}"
    answer = result.get("answer")
    return str(answer) if answer else (rationale or "—")


def history_message_text(m: AgentMessage) -> str:
    """One persisted AgentMessage -> its chat text (user input or the
    display-text projection of the assistant contract)."""
    if m.role == "user":
        content = m.content if isinstance(m.content, dict) else {}
        return str(content.get("text") or "").strip()
    content = m.content if isinstance(m.content, dict) else {}
    return contract_display_text(content).strip()


async def load_history(
    db: AsyncSession, user_id: uuid.UUID, session_id: uuid.UUID
) -> list[dict[str, str]]:
    """Recent turns of the session as compact chat messages for the LLM (Q-015).

    Oldest-first, bounded by AGENT_HISTORY_MAX_MESSAGES and per-message char
    cap. A session that does not exist or belongs to another user yields an
    EMPTY list (never an error): history enrichment must not 500 the ask and
    must not leak another user's conversation. persist_exchange still enforces
    the 403 on write.
    """
    session = await db.get(AgentSession, session_id)
    if session is None or session.user_id != user_id:
        return []
    rows = (
        (
            await db.execute(
                select(AgentMessage)
                .where(AgentMessage.session_id == session_id)
                .order_by(AgentMessage.seq.desc())
                .limit(settings.AGENT_HISTORY_MAX_MESSAGES)
            )
        )
        .scalars()
        .all()
    )
    messages: list[dict[str, str]] = []
    for m in reversed(rows):  # chronological order for the model
        text = history_message_text(m)[: settings.AGENT_HISTORY_MAX_MESSAGE_CHARS]
        if text:
            messages.append({"role": m.role, "content": text})
    return messages


async def last_pending_proposal(db: AsyncSession, session_id: uuid.UUID) -> dict[str, Any] | None:
    """The most recent discovery proposal in the session (Q-015).

    The frontend confirms with a bare confirm_discovery=true, so the ACTUAL
    query/region must be recovered from storage: the proposal was persisted as
    an assistant message (action=propose_discovery, result_ref
    kind=discovery_proposal). Returns {"query", "region"} or None."""
    row = (
        (
            await db.execute(
                select(AgentMessage)
                .where(
                    AgentMessage.session_id == session_id,
                    AgentMessage.action == "propose_discovery",
                )
                .order_by(AgentMessage.seq.desc())
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if row is None:
        return None
    ref = row.result_ref if isinstance(row.result_ref, dict) else {}
    content = row.content if isinstance(row.content, dict) else {}
    result = content.get("result") if isinstance(content.get("result"), dict) else {}
    query = str(result.get("query") or ref.get("query") or "").strip()
    if not query:
        return None
    return {"query": query, "region": result.get("region") or ref.get("region")}


def result_ref(contract: dict[str, Any]) -> dict[str, Any] | None:
    """Compact pointer so the UI can re-open results without duplicating them."""
    action = contract.get("action")
    result = contract.get("result") or {}
    filters = contract.get("filters") or {}
    if action in {"start_discovery", "get_discovery_status"} and result.get("run_id"):
        return {"kind": "discovery_run", "id": str(result["run_id"])}
    if action == "propose_discovery":
        return {
            "kind": "discovery_proposal",
            "query": result.get("query") or filters.get("q") or "",
            "region": result.get("region") or filters.get("region"),
        }
    if action == "search":
        return {
            "kind": "supplier_search",
            "q": filters.get("q") or "",
            "category": filters.get("category"),
            "region": filters.get("region"),
        }
    return None


async def persist_exchange(
    db: AsyncSession,
    user_id: uuid.UUID,
    session_id: uuid.UUID | None,
    query: str,
    contract: dict[str, Any],
) -> AgentSession:
    """Append the user + assistant messages to a session, creating one when
    session_id is absent. Title = first user message (truncated)."""
    if session_id is not None:
        session = await db.get(AgentSession, session_id)
        if session is None or session.user_id != user_id:
            raise HTTPException(403, "not your session")
    else:
        session = AgentSession(user_id=user_id, position=0)
        db.add(session)
        await db.flush()
    if not session.title:
        session.title = query.strip()[:MAX_TITLE]
    # content snapshot excludes the session_id the router adds to the response
    stored = {k: v for k, v in contract.items() if k != "session_id"}
    db.add(AgentMessage(session_id=session.id, role="user", content={"text": query}))
    db.add(
        AgentMessage(
            session_id=session.id,
            role="assistant",
            content=stored,  # unified contract verbatim (post-to_jsonable)
            action=contract.get("action"),
            result_ref=result_ref(contract),
            tool_mode=contract.get("tool_mode"),
        )
    )
    session.last_message_at = _now()
    await db.commit()
    return session
