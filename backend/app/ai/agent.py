"""Read-only agent over the LLM client.

Uses native OpenAI function-calling when the provider supports `tools`;
otherwise degrades to asking the model for a JSON action object and executes
it directly. The agent can search/read suppliers and — only with the user's
explicit consent — propose/start a discovery run. It never mutates supplier
data.

Every response uses one unified contract regardless of tool mode:
{"action", "filters", "result", "rationale", "tool_mode", "tools_unavailable_reason"}
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
import uuid
from collections import Counter
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.client import LLMError, current_usage, llm
from app.ai.json_utils import extract_json
from app.core.config import settings
from app.db.models import DiscoveryRequest, DiscoveryRun, Supplier
from app.queue.redis_arq import queue
from app.queue.topics import DISCOVER_REQUESTS

logger = logging.getLogger(__name__)

# R10: log-only error counters for the agent path (reason -> count). Reported
# on every failure so ops can grep agent_errors_total without a metrics stack.
_AGENT_ERRORS: Counter[str] = Counter()

# User-facing rationales for the degraded contract (never raw exception text).
_R10_GENERIC_RU = "Не удалось обработать запрос. Попробуйте переформулировать."
_R10_TIMEOUT_RU = (
    "Модель не ответила вовремя. Попробуйте ещё раз или упростите запрос."
)


def _json_default(o):
    if isinstance(o, Decimal):
        return float(o)
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    if isinstance(o, UUID):
        return str(o)
    raise TypeError(f"Object of type {o.__class__.__name__} is not JSON serializable")


def to_jsonable(obj):
    """Recursively coerce Decimal/datetime/UUID into JSON-safe types."""
    return json.loads(json.dumps(obj, default=_json_default))


SYSTEM = f"""You are a food-supplier discovery assistant for a purchasing manager.
Use the provided tools to search suppliers and, when justified, propose discovery runs.
Be concise and factual. Only reference suppliers returned by tools; never invent
companies or contacts.

Guardrails:
- Prefer search_suppliers first. Only if it returns fewer than {settings.DISCOVER_MIN_RESULTS} results,
  call propose_discovery and STOP — wait for the user's approval.
- NEVER call start_discovery unless the user has explicitly approved the proposed
  run (their message confirms it). Discovery is expensive: minutes of browsing
  and multiple LLM calls.
- enrich_supplier re-crawls one supplier's website and is expensive too. Call it
  ONLY when the user explicitly asks to enrich a specific supplier ("уточни
  контакты у ...", "догрузи данные", "проверь сайт"); set confirmed=true in that
  case. When a card just has empty contacts, you may SUGGEST the enrichment in
  your answer, but NEVER call the tool without that explicit request.
- Don't invent regions; only use regions the user named (RU/BY/KZ or a city).
- Always state why discovery is needed in the rationale.
- Never expose raw tool JSON to the user; speak in their language."""

FALLBACK_SYSTEM = (
    SYSTEM
    + """

You have NO function-calling capability here. Instead, reply with ONLY a JSON object:
{"action": "search" | "propose_discovery" | "start_discovery" | "get_discovery_status" | "enrich_supplier" | "answer",
 "params": {...}, "rationale": "one short sentence why",
 "answer": "short final answer if action=answer"}
- search params: {"query": "...", "limit": 5}
- propose_discovery params: {"query": "...", "region": "RU"|"BY"|"KZ"|null} — proposes, does NOT start
- start_discovery params: {"query": "...", "region": "RU"|"BY"|"KZ"|null} — only when the user
  already approved the proposal; the router still refuses without an explicit confirm flag
- get_discovery_status params: {"run_id": "..."}
- enrich_supplier params: {"supplier_id": "...", "name": "...", "fields": ["contacts","locations","categories"],
  "confirmed": true} — ONLY when the user explicitly asked to enrich that supplier
"""
)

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
            "name": "propose_discovery",
            "description": (
                "Propose (do NOT start) a web discovery run for new suppliers. "
                f"Use when search yields fewer than {settings.DISCOVER_MIN_RESULTS} results. "
                "Stop and wait for the user's approval after calling this."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "region": {"type": "string", "enum": ["RU", "BY", "KZ"]},
                    "rationale": {"type": "string"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_discovery",
            "description": (
                "Start a discovery run. Only after the user explicitly approved "
                "the propose_discovery suggestion."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "region": {"type": "string", "enum": ["RU", "BY", "KZ"]},
                    "confirmed": {"type": "boolean"},
                },
                "required": ["query", "confirmed"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_discovery_status",
            "description": "Check the status/counters of a discovery run by run_id.",
            "parameters": {
                "type": "object",
                "properties": {"run_id": {"type": "string"}},
                "required": ["run_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "enrich_supplier",
            "description": (
                "Re-crawl ONE supplier's own website to fill its card: contacts, "
                "locations, categories. R13: call ONLY on the user's explicit "
                "request ('уточни контакты', 'догрузи данные', 'проверь сайт'); "
                "when the card merely has empty contacts you may SUGGEST this "
                "tool, never call it unprompted. Set confirmed=true only when "
                "the user's message explicitly asks for the enrichment."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "supplier_id": {"type": "string"},
                    "name": {"type": "string"},
                    "fields": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["contacts", "locations", "categories"]},
                    },
                    "confirmed": {"type": "boolean"},
                },
                "required": ["confirmed"],
            },
        },
    },
]

DISCOVERY_RATE_LIMIT_KEY = "agent:discover:{user_id}"
DEEP_ENRICH_SUPPLIER_KEY = "deep_enrich:supplier:{supplier_id}"
DEEP_ENRICH_USER_KEY = "deep_enrich:user:{user_id}"
FILTERS_CACHE_KEY = "agent:filters:{sha1}"


class DiscoveryRateLimited(Exception):
    """start_discovery called inside the per-user cooldown."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"discovery cooldown: retry in {retry_after}s")


class DeepEnrichRateLimited(Exception):
    """enrich_supplier called inside the per-supplier or per-user cooldown."""

    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after
        super().__init__(f"deep enrich cooldown: retry in {retry_after}s")


async def _extract_filters(
    db_query: str,
    region: str | None,
    *,
    client=None,
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """LLM-extracted structured filters for the user's ask, cached in Redis for
    AGENT_FILTERS_CACHE_TTL_SECONDS (a cache hit skips the LLM call entirely).

    `history` (Q-015) gives the extractor the recent user turns so short
    follow-ups ("запускай", "да") resolve to the query under discussion instead
    of garbage filters. The cache key includes a digest of those turns: the
    same bare "да" must extract differently per conversation.
    """
    history = history or []
    hist_key = hashlib.sha1(
        "|".join(h.get("content", "") for h in history if h.get("role") == "user").encode()
    ).hexdigest()[:12]
    normalized = " ".join(db_query.lower().split())
    key = FILTERS_CACHE_KEY.format(
        sha1=hashlib.sha1(f"{normalized}|{region or ''}|{hist_key}".encode()).hexdigest()
    )
    try:
        redis = await queue.redis_client()
        cached = await redis.get(key)
    except Exception as e:  # Redis down must not kill the agent
        logger.warning("agent: filters cache read failed: %s", e)
        cached = None
    if cached:
        try:
            return json.loads(cached)
        except ValueError:
            pass

    user_content = db_query
    recent_user_turns = [h.get("content", "") for h in history if h.get("role") == "user"][-3:]
    if recent_user_turns:
        user_content = (
            "Conversation so far:\n"
            + "\n".join(f"- {t}" for t in recent_user_turns)
            + f"\n\nCurrent question: {db_query}"
        )

    filters: dict[str, Any] = {"q": db_query, "category": None, "region": region}
    try:
        result = await (client or llm).chat_json(
            "agent",
            "Extract structured search filters from a purchasing manager's question about "
            "food suppliers. The latest conversation turns may be shown above the current "
            "question: resolve short follow-up replies (да, запускай) against them instead "
            "of answering with the bare reply. Return STRICT JSON: "
            '{"q": "cleaned free-text query", "category": "product category or null", '
            '"region": "RU"|"BY"|"KZ"|city|null}. Use only regions/products named in the '
            "conversation; never invent values.",
            user_content,
            max_tokens=200,
            strict=True,  # R10: one harsher retry, then LLMError -> raw-query filters
        )
        if result.ok:
            data = result.data
            if data.get("q"):
                filters["q"] = str(data["q"])
            filters["category"] = data.get("category") or None
            filters["region"] = data.get("region") or region
    except LLMError as e:
        logger.warning("agent: filter extraction failed: %s", e)

    try:
        redis = await queue.redis_client()
        await redis.set(
            key,
            json.dumps(filters, ensure_ascii=False),
            ex=settings.AGENT_FILTERS_CACHE_TTL_SECONDS,
        )
    except Exception as e:
        logger.warning("agent: filters cache write failed: %s", e)
    return filters


async def _discovery_cooldown_remaining(user_id: str | None) -> int:
    """Seconds left in the per-user start_discovery cooldown (0 = allowed)."""
    if not user_id:
        return 0
    try:
        redis = await queue.redis_client()
        ttl = await redis.ttl(DISCOVERY_RATE_LIMIT_KEY.format(user_id=user_id))
        return max(ttl, 0)
    except Exception as e:
        logger.warning("agent: cooldown check failed: %s", e)
        return 0


async def _mark_discovery_started(user_id: str | None) -> None:
    if not user_id:
        return
    try:
        redis = await queue.redis_client()
        await redis.set(
            DISCOVERY_RATE_LIMIT_KEY.format(user_id=user_id),
            "1",
            ex=settings.AGENT_DISCOVER_COOLDOWN_SECONDS,
        )
    except Exception as e:
        logger.warning("agent: cooldown write failed: %s", e)


DISCOVERY_REQUEST_KEY = "discovery_req:{user_id}"


async def _discovery_request_cooldown_remaining(user_id: str | None) -> int:
    """Seconds left in the per-user discovery-request cooldown (R17)."""
    if not user_id:
        return 0
    try:
        redis = await queue.redis_client()
        ttl = await redis.ttl(DISCOVERY_REQUEST_KEY.format(user_id=user_id))
        return max(ttl, 0)
    except Exception as e:
        logger.warning("agent: request cooldown check failed: %s", e)
        return 0


async def _mark_discovery_request(user_id: str | None) -> None:
    if not user_id:
        return
    try:
        redis = await queue.redis_client()
        await redis.set(
            DISCOVERY_REQUEST_KEY.format(user_id=user_id),
            "1",
            ex=settings.DISCOVERY_REQUEST_COOLDOWN_SECONDS,
        )
    except Exception as e:
        logger.warning("agent: request cooldown write failed: %s", e)


async def _deep_enrich_cooldown_remaining(supplier_id: str, user_id: str | None) -> int:
    """Seconds left in either deep-enrich cooldown (per supplier / per user)."""
    keys: list[str] = [DEEP_ENRICH_SUPPLIER_KEY.format(supplier_id=supplier_id)]
    if user_id:
        keys.append(DEEP_ENRICH_USER_KEY.format(user_id=user_id))
    try:
        redis = await queue.redis_client()
        remaining = 0
        for key in keys:
            ttl = await redis.ttl(key)
            remaining = max(remaining, max(ttl, 0))
        return remaining
    except Exception as e:
        logger.warning("agent: deep-enrich cooldown check failed: %s", e)
        return 0


async def _mark_deep_enrich_run(supplier_id: str, user_id: str | None) -> None:
    try:
        redis = await queue.redis_client()
        await redis.set(
            DEEP_ENRICH_SUPPLIER_KEY.format(supplier_id=supplier_id),
            "1",
            ex=settings.DEEP_ENRICH_COOLDOWN_SECONDS,
        )
        if user_id:
            await redis.set(
                DEEP_ENRICH_USER_KEY.format(user_id=user_id),
                "1",
                ex=settings.DEEP_ENRICH_USER_COOLDOWN_SECONDS,
            )
    except Exception as e:
        logger.warning("agent: deep-enrich cooldown write failed: %s", e)


def _discovery_status(run: DiscoveryRun) -> dict[str, Any]:
    """Same shape as GET /discover/{run_id}."""
    return {
        "run_id": str(run.id),
        "status": run.status,
        "query": run.query,
        "region": run.region,
        "sources_found": run.sources_found,
        "sources_new": run.sources_new,
        "sources_existing": run.sources_existing,
        "suppliers_found": run.suppliers_found,
        "stats": run.stats or {},
    }


async def _exec_tool(
    db: AsyncSession,
    name: str,
    args: dict[str, Any],
    confirm_discovery: bool,
    user_id: str | None,
    client=None,
    user_role: str | None = None,
) -> dict[str, Any]:
    """Read-only tool execution (discovery start is consent-gated)."""
    if name == "search_suppliers":
        from app.services.search import search_suppliers as _search_suppliers

        q = (args.get("query") or "").strip()
        limit = min(int(args.get("limit") or 5), 20)
        # Q-016: hybrid lexical+semantic search behind the same degradation
        # contract — the embedder being down collapses to the lexical arm and
        # the tool never fails on it.
        rows = await _search_suppliers(db, q, limit)
        return {"suppliers": [_supplier_card(s) for s in rows], "count": len(rows)}
    if name == "get_supplier":
        s = None
        if args.get("supplier_id"):
            try:
                s = await db.get(Supplier, args["supplier_id"])
            except ValueError:
                s = None
        if s is None and args.get("name"):
            s = (
                (await db.execute(select(Supplier).where(Supplier.name.ilike(f"%{args['name']}%"))))
                .scalars()
                .first()
            )
        return {"supplier": _supplier_card(s) if s else None}
    if name == "propose_discovery":
        # Read-only: never starts anything. R17: for a BUYER the proposal is a
        # queued discovery request for manager approval (no run, no confirm loop).
        if user_role == "buyer":
            # the same per-user cooldown as POST /discover/requests — the agent
            # path must not be a way around it
            remaining = await _discovery_request_cooldown_remaining(user_id)
            if remaining > 0:
                return {
                    "proposed": False,
                    "rate_limited": True,
                    "retry_after_seconds": remaining,
                    "query": args.get("query") or "",
                }
            req = DiscoveryRequest(
                user_id=uuid.UUID(user_id) if user_id else None,
                query=args.get("query") or "",
                region=args.get("region"),
                rationale=args.get("rationale") or "search results were insufficient",
            )
            db.add(req)
            await db.commit()
            await _mark_discovery_request(user_id)
            return {
                "proposed": True,
                "queued_for_approval": True,
                "request_id": str(req.id),
                "query": req.query,
                "region": req.region,
                "rationale": req.rationale,
            }
        return {
            "proposed": True,
            "query": args.get("query") or "",
            "region": args.get("region"),
            "rationale": args.get("rationale") or "search results were insufficient",
        }
    if name == "start_discovery":
        if user_role == "buyer":
            # R17: start_discovery is not exposed to buyers — they queue a
            # request instead (propose_discovery does that automatically).
            return {
                "started": False,
                "refused": "buyers do not start discovery directly; the proposal "
                "was queued as a discovery request for manager approval",
            }
        if not (confirm_discovery and args.get("confirmed") is True):
            return {
                "started": False,
                "refused": "discovery not confirmed by the user; call propose_discovery "
                "and wait for explicit approval",
            }
        remaining = await _discovery_cooldown_remaining(user_id)
        if remaining > 0:
            # Surfaces as HTTP 429 from the router (the agent itself is stateless).
            raise DiscoveryRateLimited(remaining)
        run = DiscoveryRun(
            user_id=user_id,
            query=args.get("query") or "",
            region=args.get("region"),
            status="pending",
        )
        db.add(run)
        await db.commit()  # the worker polls the row: it must exist before the job runs
        await queue.enqueue(DISCOVER_REQUESTS, {"run_id": str(run.id)})
        await _mark_discovery_started(user_id)
        return {
            "started": True,
            "run_id": str(run.id),
            "status": "pending",
            "note": "discovery run started; check get_discovery_status or poll "
            f"GET /discover/{run.id} for progress",
        }
    if name == "get_discovery_status":
        import uuid as _uuid

        run = None
        raw = (args.get("run_id") or "").strip()
        try:
            run = await db.get(DiscoveryRun, _uuid.UUID(raw))
        except (ValueError, TypeError):
            run = None
        if run is None:
            return {"error": "run not found", "run_id": raw}
        if user_role == "buyer" and str(run.user_id) != (user_id or ""):
            return {"error": "run not found", "run_id": raw}  # not enumerable
        return _discovery_status(run)
    if name == "enrich_supplier":
        # R13: explicit-request-only. The tool layer enforces the consent flag;
        # the system prompt is the first guard, this check is the second.
        if args.get("confirmed") is not True:
            return {
                "refused": "deep enrich not confirmed by the user; suggest it "
                "instead and wait for an explicit request",
            }
        supplier = None
        if args.get("supplier_id"):
            try:
                supplier = await db.get(Supplier, args["supplier_id"])
            except ValueError:
                supplier = None
        if supplier is None and args.get("name"):
            supplier = (
                (await db.execute(select(Supplier).where(Supplier.name.ilike(f"%{args['name']}%"))))
                .scalars()
                .first()
            )
        if supplier is None:
            return {"error": "supplier not found"}
        remaining = await _deep_enrich_cooldown_remaining(str(supplier.id), user_id)
        if remaining > 0:
            raise DeepEnrichRateLimited(remaining)
        from app.services.deep_enrich import enrich_supplier

        result = await enrich_supplier(
            db,
            supplier,
            fields=args.get("fields") or ["contacts", "locations", "categories"],
            user_id=uuid.UUID(user_id) if user_id else None,
            client=client,
        )
        await _mark_deep_enrich_run(str(supplier.id), user_id)
        # compact for the tool-result message: never feed the model 50 urls
        unmapped = result.pop("unmapped_categories", [])
        result["unmapped_categories_top"] = unmapped[:5]
        result["supplier_name"] = supplier.name  # R14: entity chip label
        return result
    return {"error": f"unknown tool {name}"}


def _supplier_card(s: Supplier) -> dict[str, Any]:
    return {
        "id": str(s.id),
        "name": s.name,
        "description": s.description,
        "website": s.website,
        "region": s.region,
        "city": s.city,
        "price_value": s.price_value,
        "price_currency": s.price_currency,
        "price_unit": s.price_unit,
        "moq_text": s.moq_text,
        "delivery_terms": s.delivery_terms,
        "data_completeness": s.data_completeness,
    }


def _result_refs(action: str, result: Any) -> list[dict[str, str]]:
    """R14: entities this answer mentions, for the chat's side panel.

    kind: supplier | discovery_run (offer stays in the type union for the
    panel; agent answers never reference offers directly). Derived from the
    SAME ids the result carries — never invented.
    """
    refs: list[dict[str, str]] = []
    if not isinstance(result, dict):
        return refs
    # fallback mode nests the tool result: {"result": {...}, "answer": ...}
    payload = (
        result.get("result")
        if isinstance(result.get("result"), dict) and not result.get("suppliers")
        else result
    )
    if not isinstance(payload, dict):
        return refs
    if action == "search" and isinstance(payload.get("suppliers"), list):
        for s in payload["suppliers"][:10]:
            if isinstance(s, dict) and s.get("id"):
                refs.append({"kind": "supplier", "id": str(s["id"]), "label": s.get("name") or ""})
    if action in ("start_discovery", "get_discovery_status") and payload.get("run_id"):
        label = payload.get("query") or f"run {str(payload['run_id'])[:8]}"
        refs.append({"kind": "discovery_run", "id": str(payload["run_id"]), "label": label})
    if action == "answer" and payload.get("supplier_id"):  # deep enrich (R13)
        refs.append({
            "kind": "supplier",
            "id": str(payload["supplier_id"]),
            "label": payload.get("supplier_name") or "",
        })
    return refs


def _unified(
    action: str,
    filters: dict,
    result: Any,
    rationale: str,
    tool_mode: str,
    tools_unavailable_reason: str | None = None,
) -> dict[str, Any]:
    return {
        "action": action,
        "filters": filters,
        "result": result,
        # R14: entity chips for the side panel (both tool modes + error contract)
        "result_refs": _result_refs(action, result),
        "rationale": rationale,
        "tool_mode": tool_mode,
        "tools_unavailable_reason": tools_unavailable_reason,
    }


def _normalize_fallback_action(action: str) -> str:
    return {
        "search_suppliers": "search",
        "search": "search",
        "propose_discovery": "propose_discovery",
        "start_discovery": "start_discovery",
        "get_discovery_status": "get_discovery_status",
        "enrich_supplier": "enrich_supplier",
        "discover": "propose_discovery",  # legacy fallback verb
    }.get(action, "answer")


def validate_tool_call(name: str, args: Any) -> list[str]:
    """Schema-lite validation of a native tool call against TOOLS parameters.

    Returns a list of problems; empty means the call is executable. Runs BEFORE
    _exec_tool so a malformed call is counted (stats.llm.tool_call_schema_failures)
    and reported back to the model instead of crashing or silently mis-executing.
    """
    if not isinstance(args, dict):
        return ["args is not an object"]
    spec = next((t["function"] for t in TOOLS if t["function"]["name"] == name), None)
    if spec is None:
        return [f"unknown tool: {name}"]
    params = spec.get("parameters") or {}
    problems: list[str] = []
    for req in params.get("required") or []:
        if args.get(req) in (None, ""):
            problems.append(f"missing required arg: {req}")
    for key, prop in (params.get("properties") or {}).items():
        if key not in args or args[key] is None:
            continue
        val = args[key]
        expected = prop.get("type")
        if expected == "integer" and (isinstance(val, bool) or not isinstance(val, int)):
            problems.append(f"arg {key}: expected integer, got {type(val).__name__}")
        elif expected == "boolean" and not isinstance(val, bool):
            problems.append(f"arg {key}: expected boolean, got {type(val).__name__}")
        elif expected == "string" and not isinstance(val, str):
            problems.append(f"arg {key}: expected string, got {type(val).__name__}")
        if "enum" in prop and isinstance(val, str) and val not in prop["enum"]:
            problems.append(f"arg {key}: {val!r} not in {prop['enum']}")
    return problems


def _agent_error_contract(
    filters: dict,
    tool_mode: str,
    reason: str,
    rationale: str,
    cid: str,
    exc: Exception | None = None,
) -> dict[str, Any]:
    """R10 unified contract for a failed ask: an empty search result plus a
    user-facing rationale. `tools_unavailable_reason` carries the exception
    CLASS NAME only — the raw message may contain internals/keys and never
    reaches the user."""
    _AGENT_ERRORS[reason] += 1
    logger.error(
        "agent[%s]: degraded to fallback contract reason=%s agent_errors_total=%s",
        cid,
        reason,
        dict(_AGENT_ERRORS),
        exc_info=exc,
    )
    return _unified("search", filters, {"items": []}, rationale, tool_mode, reason)


async def run_agent(
    db: AsyncSession,
    query: str,
    confirm_discovery: bool = False,
    user_id: str | None = None,
    client=None,
    history: list[dict[str, str]] | None = None,
    proposal: dict[str, Any] | None = None,
    user_role: str | None = None,
) -> dict[str, Any]:
    """Answer a user query; always returns the unified output contract.

    `client` (R4) lets a user-owned request run on their own LLM config;
    defaults to the system singleton.

    `history` (Q-015): prior turns of the session (oldest-first, already
    projected to compact display text by the router) replayed between the
    system prompt and the current query in BOTH tool modes, so follow-ups like
    "запускай" are understood without re-stating the request.

    `proposal` (Q-015): the pending discovery proposal recovered by the router
    from session storage when confirm_discovery=true; its ACTUAL query/region
    are injected into the system prompt so the confirm loop starts the run
    instead of asking for the query again. With it, filters come straight from
    the proposal — no filter-extraction call on a bare "да".

    R10 resilience: any LLM/parse/DB hiccup degrades to the fallback contract
    (action=search, empty items, user-facing rationale) instead of a 500. Only
    DiscoveryRateLimited propagates — the router maps it to HTTP 429 so the UI
    can show the cooldown. The whole path is bounded by AGENT_LLM_TIMEOUT_SECONDS.
    """
    client = client or llm
    history = _sanitize_history(history)
    cid = uuid.uuid4().hex[:8]
    started = time.monotonic()
    try:
        caps = await client.probe_capabilities()
    except Exception as e:  # a crashing probe must not become a 500 either
        logger.error("agent[%s]: capability probe crashed: %s", cid, e)
        caps = None
    mode = "native" if (caps is not None and caps.reachable and caps.tools) else "json_fallback"
    filters: dict[str, Any] = {}  # preserved into the error contract once extracted
    try:
        if caps is None or not caps.reachable:
            raise LLMError(f"LLM provider unreachable: {caps.detail if caps else 'probe failed'}")
        if confirm_discovery and proposal and proposal.get("query"):
            # Q-015: a confirmed proposal IS the filter context — a bare "да"
            # must not run through query extraction and produce garbage.
            filters = {
                "q": str(proposal["query"]),
                "category": None,
                "region": proposal.get("region"),
            }
        else:
            filters = await _extract_filters(query, None, client=client, history=history)
        if caps.tools:
            runner = _run_native(
                db,
                query,
                filters,
                confirm_discovery,
                user_id,
                client=client,
                history=history,
                proposal=proposal,
                user_role=user_role,
            )
        else:
            runner = _run_fallback(
                db,
                query,
                filters,
                confirm_discovery,
                user_id,
                "provider does not support function calling",
                client=client,
                history=history,
                proposal=proposal,
                user_role=user_role,
            )
        unified = await asyncio.wait_for(runner, timeout=settings.AGENT_LLM_TIMEOUT_SECONDS)
        if settings.AGENT_DEEP_ENRICH_AUTO:
            unified = await _maybe_auto_deep_enrich(db, unified, user_id, client=client)
        return unified
    except (DiscoveryRateLimited, DeepEnrichRateLimited):
        raise  # consent/cooldown contract: the router turns this into HTTP 429
    except TimeoutError:
        logger.warning(
            "agent[%s]: exceeded AGENT_LLM_TIMEOUT_SECONDS=%ds after %.1fs",
            cid,
            settings.AGENT_LLM_TIMEOUT_SECONDS,
            time.monotonic() - started,
        )
        return _agent_error_contract(
            filters, mode, "TimeoutError", _R10_TIMEOUT_RU, cid
        )
    except Exception as e:
        return _agent_error_contract(filters, mode, type(e).__name__, _R10_GENERIC_RU, cid, exc=e)


def _sanitize_history(history: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Defensive pass over router-supplied history (Q-015): keep only well-formed
    user/assistant text entries, drop empties. A malformed entry must never
    crash the ask (R10)."""
    out: list[dict[str, str]] = []
    for h in history or []:
        if not isinstance(h, dict):
            continue
        role = h.get("role")
        content = h.get("content")
        if role not in {"user", "assistant"} or not isinstance(content, str) or not content.strip():
            continue
        out.append({"role": role, "content": content})
    return out


async def _maybe_auto_deep_enrich(
    db: AsyncSession, unified: dict[str, Any], user_id: str | None, client=None
) -> dict[str, Any]:
    """AGENT_DEEP_ENRICH_AUTO (R13, default off): after a search answer, run
    ONE bounded deep enrich (depth 1, 5 pages) for the top supplier whose card
    has empty contacts. Best-effort: any failure is logged and the unified
    contract goes out untouched. Trade-off documented in the README: with the
    flag on, a search answer can take up to ~30s longer and spend extra LLM
    tokens (extraction) — bounded by the same cooldowns as the manual tool."""
    try:
        result = unified.get("result") or {}
        rows = result.get("suppliers") if isinstance(result, dict) else None
        if not rows or not isinstance(rows, list):
            return unified
        top = rows[0] or {}
        sid = top.get("id")
        if not sid:
            return unified
        from sqlalchemy import func as _func, select as _select

        from app.db.models import SupplierContact
        from app.services.deep_enrich import auto_deep_enrich

        n_contacts = (
            await db.execute(
                _select(_func.count())
                .select_from(SupplierContact)
                .where(SupplierContact.supplier_id == sid)
            )
        ).scalar_one()
        if n_contacts > 0:
            return unified
        supplier = await db.get(Supplier, sid)
        if supplier is None:
            return unified
        remaining = await _deep_enrich_cooldown_remaining(sid, user_id)
        if remaining > 0:
            unified["deep_enrich"] = {
                "auto": True,
                "skipped": "cooldown",
                "retry_after_seconds": remaining,
            }
            return unified
        enrich = await auto_deep_enrich(
            db, supplier, user_id=uuid.UUID(user_id) if user_id else None, client=client
        )
        enrich["auto"] = True
        unified["deep_enrich"] = enrich
        # refresh the top card so the answer reflects what was just found
        if enrich.get("updated"):
            top.update(_supplier_card(supplier))
    except DeepEnrichRateLimited:  # defensive: cooldowns are pre-checked above
        return unified
    except Exception as e:  # auto mode is a bonus, never a failure surface
        logger.warning("agent: auto deep enrich skipped: %s", e)
    return unified


def _proposal_note(proposal: dict[str, Any] | None) -> str:
    """System-prompt injection for a confirmed run (Q-015): carries the ACTUAL
    query/region recovered from session storage, so the model does not have to
    re-ask for the request it just proposed."""
    if not (proposal and proposal.get("query")):
        return (
            "\n\nThe user has APPROVED the discovery run you proposed earlier. "
            "Call start_discovery now with confirmed=true using the same query, "
            "then report the run_id."
        )
    region = proposal.get("region")
    return (
        "\n\nThe user has APPROVED the discovery run you proposed earlier. "
        f"Call start_discovery NOW with confirmed=true, query={proposal['query']}"
        + (f", region={region}" if region else "")
        + ". Do NOT ask for the query again; start the run immediately, then report the run_id."
    )


async def _run_native(
    db: AsyncSession,
    query: str,
    filters: dict,
    confirm_discovery: bool,
    user_id: str | None,
    client=None,
    history: list[dict[str, str]] | None = None,
    proposal: dict[str, Any] | None = None,
    user_role: str | None = None,
) -> dict[str, Any]:
    mode = "native"
    system = SYSTEM
    if confirm_discovery:
        # The frontend passed the consent flag for a previously proposed run;
        # Q-015: inject the ACTUAL proposal query/region recovered from session
        # storage so the confirm loop starts the run instead of re-asking.
        system += _proposal_note(proposal)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system},
        # Q-015: conversation memory — prior turns sit between the system
        # prompt and the current query.
        *(history or []),
        {"role": "user", "content": query},
    ]
    model = settings.LLM_MODEL_AGENT or settings.LLM_MODEL
    answer = ""
    rationale = ""
    last_action = "search"
    last_result: Any = None
    started_run: dict | None = None
    proposal: dict | None = None

    # R10: a mid-loop LLM/DB failure degrades to the contract instead of a 500.
    # DiscoveryRateLimited still propagates: it is a consent/cooldown signal,
    # not a malfunction (the router maps it to 429).
    try:
        for _ in range(4):  # bounded tool loop
            msg = await (client or llm).chat(
                messages, model, task="agent", temperature=0.2, tools=TOOLS, tool_choice="auto"
            )
            calls = msg.get("tool_calls") or []
            messages.append(msg)
            if not calls:
                answer = (msg.get("content") or "").strip()
                break
            for call in calls:
                fn = call.get("function") or {}
                name = fn.get("name") or ""
                raw = fn.get("args", fn.get("arguments") or "{}")
                parsed = raw if isinstance(raw, dict) else (extract_json(raw) or {})
                problems = validate_tool_call(name, parsed)
                if problems:
                    usage = current_usage()
                    if usage is not None:
                        usage.tool_call_schema_failures += 1
                    logger.warning(
                        "agent: invalid tool call %s (%s): %s", name, raw, "; ".join(problems)
                    )
                    result = {"error": "invalid_tool_call", "problems": problems}
                else:
                    result = await _exec_tool(
                        db,
                        name,
                        parsed if isinstance(parsed, dict) else {},
                        confirm_discovery,
                        user_id,
                        client=client,
                        user_role=user_role,
                    )
                rationale = rationale or str(parsed.get("rationale") or "")
                last_action = name
                last_result = result
                if name == "propose_discovery" and result.get("proposed"):
                    proposal = result
                if name == "start_discovery" and result.get("started"):
                    started_run = result
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        # to_jsonable: tool results carry Postgres Numeric columns as
                        # Decimal (price_value, rating, data_completeness); a plain
                        # json.dumps here raised TypeError -> HTTP 500 (agent.py:519).
                        "content": json.dumps(to_jsonable(result), ensure_ascii=False)[:4000],
                    }
                )
    except (DiscoveryRateLimited, DeepEnrichRateLimited):
        raise
    except Exception as e:
        cid = uuid.uuid4().hex[:8]
        return _agent_error_contract(filters, mode, type(e).__name__, _R10_GENERIC_RU, cid, exc=e)
    if not answer:
        answer = "(tool loop exhausted without a final answer)"

    if started_run is not None:
        return _unified(
            "start_discovery", filters, to_jsonable(started_run), rationale or answer, mode
        )
    if proposal is not None:
        return _unified(
            "propose_discovery",
            filters,
            to_jsonable({**proposal, "awaiting_confirmation": True}),
            rationale or proposal.get("rationale") or answer,
            mode,
        )
    return _unified(
        "search"
        if last_action == "search_suppliers"
        else ("get_discovery_status" if last_action == "get_discovery_status" else "answer"),
        filters,
        to_jsonable(last_result) if last_result is not None else {"answer": answer},
        rationale or answer,
        mode,
    )


async def _run_fallback(
    db: AsyncSession,
    query: str,
    filters: dict,
    confirm_discovery: bool,
    user_id: str | None,
    tools_unavailable_reason: str,
    client=None,
    history: list[dict[str, str]] | None = None,
    proposal: dict[str, Any] | None = None,
    user_role: str | None = None,
) -> dict[str, Any]:
    mode = "json_fallback"
    fallback_system = FALLBACK_SYSTEM
    if confirm_discovery:
        fallback_system += _proposal_note(proposal)
    # R10: strict=True — one harsher "ONLY JSON" retry, then LLMOutputError,
    # which the except below turns into the degraded contract (never a 500).
    # Q-015: history goes between system and user so json_fallback mode keeps
    # conversation context too; passed only when non-empty (legacy callers of
    # chat_json keep their exact call shape).
    try:
        if history:
            result = await (client or llm).chat_json(
                "agent", fallback_system, query, max_tokens=512, strict=True, history=history
            )
        else:
            result = await (client or llm).chat_json(
                "agent", fallback_system, query, max_tokens=512, strict=True
            )
        if not result.ok:  # unreachable with strict=True; defensive
            raise LLMError(f"agent fallback produced no usable JSON: {result.error}")
        decision = result.data
        action = _normalize_fallback_action(decision.get("action") or "answer")
        params = decision.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        if action == "start_discovery" and confirm_discovery and proposal:
            # Q-015: the model was told the approved proposal in the system
            # prompt; backfill missing params from it so the run never starts
            # with an empty query.
            if not params.get("query"):
                params["query"] = proposal.get("query")
            if proposal.get("region") and not params.get("region"):
                params["region"] = proposal.get("region")
        answer = decision.get("answer") or ""
        rationale = decision.get("rationale") or ""

        if action == "answer":
            return _unified(
                "answer", filters, {"answer": answer}, rationale, mode, tools_unavailable_reason
            )

        if action == "start_discovery":
            # The router decides: without the request-level confirm flag, refuse and
            # degrade to a proposal.
            if not confirm_discovery:
                proposal = {
                    "proposed": True,
                    "query": params.get("query") or "",
                    "region": params.get("region"),
                    "rationale": rationale or "discovery requires your confirmation",
                    "awaiting_confirmation": True,
                }
                return _unified(
                    "propose_discovery",
                    filters,
                    proposal,
                    rationale or proposal["rationale"],
                    mode,
                    tools_unavailable_reason,
                )

        tool_name = {"search": "search_suppliers"}.get(action, action)
        # to_jsonable: keep the contract JSON-safe even if a tool result grows a
        # Decimal/datetime/UUID field (search_suppliers returns Numeric columns).
        tool_result = to_jsonable(
            await _exec_tool(
                db, tool_name, params, confirm_discovery, user_id,
                client=client, user_role=user_role,
            )
        )
    except (DiscoveryRateLimited, DeepEnrichRateLimited):
        raise  # consent/cooldown contract: the router turns this into HTTP 429
    except Exception as e:
        cid = uuid.uuid4().hex[:8]
        return _agent_error_contract(filters, mode, type(e).__name__, _R10_GENERIC_RU, cid, exc=e)
    if action == "propose_discovery":
        tool_result = {**tool_result, "awaiting_confirmation": True}
        return _unified(
            action,
            filters,
            tool_result,
            rationale or str(tool_result.get("rationale") or ""),
            mode,
            tools_unavailable_reason,
        )
    if action == "start_discovery" and not tool_result.get("started"):
        return _unified(action, filters, tool_result, rationale, mode, tools_unavailable_reason)

    try:
        summary = await (client or llm).chat_text(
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
    return _unified(
        action,
        filters,
        {"result": tool_result, "answer": answer},
        rationale or answer,
        mode,
        tools_unavailable_reason,
    )
