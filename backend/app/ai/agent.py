"""Read-only agent over the LLM client.

Uses native OpenAI function-calling when the provider supports `tools`;
otherwise degrades to asking the model for a JSON action object and executes
it directly. The agent can only search/read suppliers and start a discovery
run — never mutate supplier data.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import LLMError, llm
from app.ai.json_utils import extract_json
from app.core.config import settings
from app.db.models import DiscoveryRun, Supplier
from app.queue.redis_arq import queue
from app.queue.topics import DISCOVER_REQUESTS

logger = logging.getLogger(__name__)

SYSTEM = """You are a food-supplier discovery assistant for a purchasing manager.
Use the provided tools to search suppliers and start discovery runs. Be concise and factual.
Only reference suppliers returned by tools; never invent companies or contacts."""

FALLBACK_SYSTEM = SYSTEM + """
You have NO function-calling capability here. Instead, reply with ONLY a JSON object:
{"action": "search_suppliers" | "get_supplier" | "discover" | "answer",
 "args": {...}, "answer": "short final answer if action=answer"}
- search_suppliers args: {"query": "...", "limit": 5}
- get_supplier args: {"supplier_id": "..."} or {"name": "..."}
- discover args: {"query": "...", "region": "RU"|"BY"|"KZ"|null}
"""

TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_suppliers",
            "description": "Search known suppliers by free-text query.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_supplier",
            "description": "Fetch one supplier by id or exact-ish name.",
            "parameters": {
                "type": "object",
                "properties": {
                    "supplier_id": {"type": "string"},
                    "name": {"type": "string"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "discover",
            "description": "Start a web discovery run for new food suppliers.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "region": {"type": "string", "enum": ["RU", "BY", "KZ"]},
                },
                "required": ["query"],
            },
        },
    },
]


def _supplier_card(s: Supplier) -> dict[str, Any]:
    return {
        "id": str(s.id), "name": s.name, "description": s.description,
        "website": s.website, "region": s.region, "city": s.city,
        "price_value": s.price_value, "price_currency": s.price_currency,
        "price_unit": s.price_unit, "moq_text": s.moq_text,
        "delivery_terms": s.delivery_terms, "data_completeness": s.data_completeness,
    }


async def _exec_tool(db: AsyncSession, name: str, args: dict[str, Any]) -> dict[str, Any]:
    """Read-only tool execution. Returns a JSON-serializable result."""
    if name == "search_suppliers":
        q = (args.get("query") or "").strip()
        limit = min(int(args.get("limit") or 5), 20)
        like = f"%{q}%"
        rows = (await db.execute(
            select(Supplier).where(or_(
                Supplier.name.ilike(like),
                Supplier.description.ilike(like),
            )).limit(limit)
        )).scalars().all()
        return {"suppliers": [_supplier_card(s) for s in rows]}
    if name == "get_supplier":
        s = None
        if args.get("supplier_id"):
            try:
                s = await db.get(Supplier, args["supplier_id"])
            except ValueError:
                s = None
        if s is None and args.get("name"):
            s = (await db.execute(
                select(Supplier).where(Supplier.name.ilike(f"%{args['name']}%"))
            )).scalars().first()
        return {"supplier": _supplier_card(s) if s else None}
    if name == "discover":
        run = DiscoveryRun(user_id=None, query=args.get("query") or "",
                           region=args.get("region"), status="pending")
        db.add(run)
        await db.flush()
        await queue.enqueue(DISCOVER_REQUESTS, {"run_id": str(run.id)})
        return {"run_id": str(run.id), "status": "pending",
                "note": "discovery run started; results appear when it finishes"}
    return {"error": f"unknown tool {name}"}


async def run_agent(db: AsyncSession, query: str) -> dict[str, Any]:
    """Answer a user query; returns answer + which tool mode was used."""
    actions: list[dict[str, Any]] = []
    try:
        caps = await llm.probe_capabilities()
    except LLMError as e:
        logger.error("agent: capability probe failed: %s", e)
        caps = None

    if caps is None or not caps.reachable:
        raise LLMError("LLM provider unreachable; agent unavailable")

    if caps.tools:
        mode = "native"
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": query},
        ]
        model = settings.LLM_MODEL_AGENT or settings.LLM_MODEL
        answer = ""
        for _ in range(4):  # bounded tool loop
            msg = await llm.chat(messages, model, temperature=0.2, tools=TOOLS, tool_choice="auto")
            calls = msg.get("tool_calls") or []
            messages.append(msg)
            if not calls:
                answer = (msg.get("content") or "").strip()
                break
            for call in calls:
                fn = (call.get("function") or {})
                name = fn.get("name") or ""
                raw = fn.get("args", fn.get("arguments") or "{}")
                parsed = raw if isinstance(raw, dict) else (extract_json(raw) or {})
                result = await _exec_tool(db, name, parsed if isinstance(parsed, dict) else {})
                actions.append({"tool": name, "args": parsed, "result": result})
                messages.append({"role": "tool", "tool_call_id": call.get("id"),
                                 "content": json.dumps(result, ensure_ascii=False)[:4000]})
        if not answer:
            answer = "(tool loop exhausted without a final answer)"
        return {"answer": answer, "tool_mode": mode, "actions": actions}

    # Degraded mode: no native tools; ask for a JSON action and execute once.
    mode = "json_fallback"
    model = settings.LLM_MODEL_AGENT or settings.LLM_MODEL
    result = await llm.chat_json("agent", FALLBACK_SYSTEM, query, max_tokens=512)
    if not result.ok:
        raise LLMError(f"agent fallback produced no usable JSON: {result.error}")
    decision = result.data
    action = decision.get("action") or "answer"
    args = decision.get("args") or {}
    if not isinstance(args, dict):
        args = {}
    answer = decision.get("answer") or ""
    if action in {"search_suppliers", "get_supplier", "discover"}:
        tool_result = await _exec_tool(db, action, args)
        actions.append({"tool": action, "args": args, "result_summary": str(tool_result)[:200]})
        try:
            summary = await llm.chat_text(
                "agent",
                SYSTEM,
                f"User question: {query}\nTool {action} returned:\n{tool_result}\n"
                "Summarize concisely in the user's language.",
                max_tokens=400,
            )
            answer = summary or answer
        except LLMError as e:
            logger.warning("agent fallback summary failed: %s", e)
            answer = answer or str(tool_result)[:1000]
    return {"answer": answer, "tool_mode": mode, "actions": actions}
