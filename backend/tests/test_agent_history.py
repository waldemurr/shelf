"""R8: agent conversations — folder/session CRUD, ownership (403 cross-user),
ask persistence, reorder/move, folder delete reparents sessions to root."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.api.routers import agent as agent_router
from app.api.routers import agent_history as ah
from app.db.models import AgentMessage, AgentSession, User

CONTRACT = {
    "action": "search",
    "filters": {"q": "мука оптом", "category": None, "region": "BY"},
    "result": {"items": [], "suppliers": [], "count": 0},
    "rationale": "нашлось мало",
    "tool_mode": "native",
    "tools_unavailable_reason": None,
}


async def _user(db_session, tag: str) -> User:
    u = User(email=f"hist-{tag}-{uuid.uuid4().hex[:8]}@t.ru", password_hash="x")
    db_session.add(u)
    await db_session.flush()
    return u


# ---- folders ------------------------------------------------------------------


async def test_folder_crud_and_ownership(db_session):
    a = await _user(db_session, "a")
    b = await _user(db_session, "b")

    folder = await ah.create_folder(ah.FolderIn(name="Поставщики BY"), db_session, a)
    assert folder["name"] == "Поставщики BY" and folder["position"] == 0
    second = await ah.create_folder(ah.FolderIn(name="RU"), db_session, a)
    assert second["position"] == 1

    rows = await ah.list_folders(db_session, a)
    assert [r["name"] for r in rows] == ["Поставщики BY", "RU"]

    # cross-user: 403, unknown: 404
    with pytest.raises(HTTPException) as e:
        await ah.rename_folder(uuid.UUID(folder["id"]), ah.FolderPatch(name="x"), db_session, b)
    assert e.value.status_code == 403
    with pytest.raises(HTTPException) as e:
        await ah.delete_folder(uuid.UUID(folder["id"]), db_session, b)
    assert e.value.status_code == 403
    renamed = await ah.rename_folder(uuid.UUID(folder["id"]), ah.FolderPatch(name="BY-2"), db_session, a)
    assert renamed["name"] == "BY-2"
    with pytest.raises(HTTPException):
        await ah.delete_folder(uuid.uuid4(), db_session, a)

    await ah.delete_folder(uuid.UUID(folder["id"]), db_session, a)
    assert len(await ah.list_folders(db_session, a)) == 1


async def test_folder_delete_reparents_sessions_to_root(db_session):
    """Documented decision: reparent, NOT cascade-delete."""
    a = await _user(db_session, "rp")
    folder = await ah.create_folder(ah.FolderIn(name="F"), db_session, a)
    s = await ah.create_session(
        ah.SessionIn(folder_id=uuid.UUID(folder["id"]), title="chat"), db_session, a
    )
    await ah.delete_folder(uuid.UUID(folder["id"]), db_session, a)
    sessions = await ah.list_sessions(db_session, a)
    assert len(sessions) == 1 and sessions[0]["folder_id"] is None
    assert sessions[0]["id"] == s["id"]


# ---- sessions ------------------------------------------------------------------


async def test_session_crud_ownership_move_reorder(db_session):
    a = await _user(db_session, "s")
    b = await _user(db_session, "s2")
    f1 = await ah.create_folder(ah.FolderIn(name="F1"), db_session, a)
    f2 = await ah.create_folder(ah.FolderIn(name="F2"), db_session, a)

    s1 = await ah.create_session(ah.SessionIn(title="первый"), db_session, a)
    s2 = await ah.create_session(ah.SessionIn(title="второй"), db_session, a)
    s3 = await ah.create_session(
        ah.SessionIn(folder_id=uuid.UUID(f1["id"]), title="в папке"), db_session, a
    )
    assert s1["position"] == 0 and s2["position"] == 1 and s3["position"] == 2

    with pytest.raises(HTTPException) as e:
        await ah.list_messages(uuid.UUID(s1["id"]), db_session, b)
    assert e.value.status_code == 403

    # reorder: s2 before s1
    await ah.reorder_sessions(
        uuid.UUID(s2["id"]),
        ah.ReorderIn(ordered_ids=[uuid.UUID(s2["id"]), uuid.UUID(s1["id"]), uuid.UUID(s3["id"])]),
        db_session,
        a,
    )
    rows = {r["id"]: r["position"] for r in await ah.list_sessions(db_session, a)}
    assert rows[s2["id"]] == 0 and rows[s1["id"]] == 1 and rows[s3["id"]] == 2

    # move between folders + to root
    moved = await ah.move_session(
        uuid.UUID(s2["id"]), ah.MoveIn(folder_id=uuid.UUID(f2["id"])), db_session, a
    )
    assert moved["folder_id"] == f2["id"]
    moved_root = await ah.move_session(
        uuid.UUID(s2["id"]), ah.MoveIn(folder_id=None), db_session, a
    )
    assert moved_root["folder_id"] is None

    # move into a foreign folder -> 403
    fb = await ah.create_folder(ah.FolderIn(name="B"), db_session, b)
    with pytest.raises(HTTPException) as e:
        await ah.move_session(
            uuid.UUID(s2["id"]), ah.MoveIn(folder_id=uuid.UUID(fb["id"])), db_session, a
        )
    assert e.value.status_code == 403

    # delete cascades messages
    await ah.persist_exchange(db_session, a.id, uuid.UUID(s1["id"]), "вопрос", CONTRACT)
    await ah.delete_session(uuid.UUID(s1["id"]), db_session, a)
    left = (
        (
            await db_session.execute(
                select(AgentMessage).where(AgentMessage.session_id == uuid.UUID(s1["id"]))
            )
        )
        .scalars()
        .all()
    )
    assert left == []


# ---- persist_exchange ----------------------------------------------------------


async def test_persist_exchange_creates_session_and_appends(db_session):
    a = await _user(db_session, "p")
    session = await ah.persist_exchange(db_session, a.id, None, "где купить муку?", CONTRACT)
    assert session.title == "где купить муку?"  # first user message, truncated
    msgs = await ah.list_messages(session.id, db_session, a)
    assert len(msgs) == 2
    assert msgs[0]["role"] == "user" and msgs[0]["content"] == {"text": "где купить муку?"}
    assert msgs[1]["role"] == "assistant"
    assert msgs[1]["action"] == "search"
    assert msgs[1]["tool_mode"] == "native"
    assert "session_id" not in msgs[1]["content"]  # stored contract is clean
    assert msgs[1]["result_ref"] == {
        "kind": "supplier_search",
        "q": "мука оптом",
        "category": None,
        "region": "BY",
    }

    # second exchange lands in the same session; the title stays the first one
    await ah.persist_exchange(db_session, a.id, session.id, "а сахар?", CONTRACT)
    msgs = await ah.list_messages(session.id, db_session, a)
    assert len(msgs) == 4 and session.title == "где купить муку?"


async def test_persist_exchange_cross_user_session_403(db_session):
    a = await _user(db_session, "x")
    b = await _user(db_session, "y")
    session = await ah.persist_exchange(db_session, a.id, None, "q", CONTRACT)
    with pytest.raises(HTTPException) as e:
        await ah.persist_exchange(db_session, b.id, session.id, "q2", CONTRACT)
    assert e.value.status_code == 403


def test_result_ref_shapes():
    run = {**CONTRACT, "action": "start_discovery", "result": {"started": True, "run_id": "r-1"}}
    assert ah.result_ref(run) == {"kind": "discovery_run", "id": "r-1"}
    prop = {**CONTRACT, "action": "propose_discovery", "result": {"proposed": True, "query": "сахар", "region": "BY"}}
    assert ah.result_ref(prop)["kind"] == "discovery_proposal"
    assert ah.result_ref({**CONTRACT, "action": "answer"}) is None


# ---- /agent/ask integration ------------------------------------------------------


async def test_ask_appends_messages_to_session(db_session, monkeypatch):
    a = await _user(db_session, "ask")

    async def fake_run_agent(db, query, confirm_discovery=False, user_id=None, client=None, user_role=None,
                             history=None, proposal=None):
        return {**CONTRACT, "rationale": f"ответ на {query}"}

    monkeypatch.setattr(agent_router, "run_agent", fake_run_agent)

    # no session_id -> a session is created automatically and returned
    res1 = await agent_router.ask(
        agent_router.AgentAskIn(query="мука оптом в минске"), db_session, a
    )
    assert res1["session_id"]
    sid = uuid.UUID(res1["session_id"])
    msgs = await ah.list_messages(sid, db_session, a)
    assert len(msgs) == 2

    # explicit session_id -> appended to that session
    res2 = await agent_router.ask(
        agent_router.AgentAskIn(query="а сахар?", session_id=sid), db_session, a
    )
    assert res2["session_id"] == res1["session_id"]
    msgs = await ah.list_messages(sid, db_session, a)
    assert len(msgs) == 4
    session = await db_session.get(AgentSession, sid)
    assert session.title == "мука оптом в минске"  # truncated first user message

    # foreign session -> 403 from the ask path too
    b = await _user(db_session, "ask-b")
    with pytest.raises(HTTPException) as e:
        await agent_router.ask(
            agent_router.AgentAskIn(query="чужое", session_id=sid), db_session, b
        )
    assert e.value.status_code == 403


async def test_ask_title_truncated_to_column_limit(db_session, monkeypatch):
    a = await _user(db_session, "trunc")

    async def fake_run_agent(db, query, confirm_discovery=False, user_id=None, client=None, user_role=None,
                             history=None, proposal=None):
        return CONTRACT

    monkeypatch.setattr(agent_router, "run_agent", fake_run_agent)
    long_q = "сахар " * 80  # 480 chars > 256 column limit
    res = await agent_router.ask(agent_router.AgentAskIn(query=long_q), db_session, a)
    session = await db_session.get(AgentSession, uuid.UUID(res["session_id"]))
    assert len(session.title) == ah.MAX_TITLE
