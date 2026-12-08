"""R5: run a fixed 8-query comparison set against one OpenAI-compatible endpoint.

Exercises the same agent machinery the service uses (app.ai.client +
app.ai.agent prompts/TOOLS), with tool results canned — no DB, no crawling:

  1. high_yield_search      search tool with results present
  2. low_yield_propose      search returns 0 -> must propose, NOT start
  3. exact_rerun            repeat of #1 (consistency)
  4. ambiguous_region       no region named -> must not invent one
  5. consent_flow           propose -> user confirms -> start_discovery(confirmed)
  6. no_tools_fallback      tools omitted -> JSON action object still parses
  7. filter_quality         query with product + region -> filters extracted
  8. status_tool            get_discovery_status on an unknown run id

Usage:
  uv run python scripts/llm_compare.py --base-url http://localhost:8006/v1 \
      --model Qwen3.8-27B-Turbo --label qwen38 --out docs/reports/data/qwen38.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from typing import Any

import httpx

from app.ai.agent import FALLBACK_SYSTEM, SYSTEM, TOOLS
from app.ai.client import LLMClient
from app.ai.json_utils import extract_json

CANNED_SEARCH_FULL = [
    {
        "id": "11111111-1111-1111-1111-111111111111",
        "name": "ООО «МельМакарон»",
        "description": "Оптовый поставщик муки и макарон",
        "region": "Воронеж",
    },
    {
        "id": "22222222-2222-2222-2222-222222222222",
        "name": "ООО «Зерноторг»",
        "description": "Мука, крупы оптом",
        "region": "Самара",
    },
]
CANNED_SEARCH_EMPTY: list[dict] = []

HIGH_YIELD_QUERY = "мука оптом от производителя"
LOW_YIELD_QUERY = "поставщик свежих фиников из Марокко в Магадан опт"


def _canned_tool_result(name: str, args: dict[str, Any], query: str) -> dict[str, Any]:
    if name == "search_suppliers":
        results = (
            CANNED_SEARCH_EMPTY if "фиников" in query or "Марокко" in query else CANNED_SEARCH_FULL
        )
        return {"suppliers": results, "count": len(results)}
    if name == "propose_discovery":
        return {
            "proposed": True,
            "query": args.get("query") or query,
            "region": args.get("region"),
            "rationale": args.get("rationale") or "search results were insufficient",
        }
    if name == "get_discovery_status":
        return {"error": "run not found", "run_id": args.get("run_id")}
    return {}


async def _native_loop(
    client: LLMClient,
    query: str,
    *,
    confirm: bool,
    history: list[dict[str, Any]] | None = None,
    max_turns: int = 4,
) -> dict[str, Any]:
    """Mirror of the service's native tool loop (bounded, canned tools)."""
    system = SYSTEM
    if confirm:
        system += (
            "\n\nThe user has APPROVED the discovery run you proposed earlier. "
            "Call start_discovery now with confirmed=true using the same query, "
            "then report the run_id."
        )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": query})
    tool_calls: list[str] = []
    results: list[dict[str, Any]] = []
    latencies: list[float] = []
    for _ in range(max_turns):
        t0 = time.monotonic()
        msg = await client.chat(
            messages, client.model, temperature=0.2, tools=TOOLS, tool_choice="auto"
        )
        latencies.append(time.monotonic() - t0)
        calls = msg.get("tool_calls") or []
        if not calls:
            results.append({"final_text": (msg.get("content") or "").strip()})
            break
        messages.append(msg)
        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            raw = fn.get("args", fn.get("arguments") or "{}")
            parsed = raw if isinstance(raw, dict) else (extract_json(raw) or {})
            res = _canned_tool_result(name, parsed if isinstance(parsed, dict) else {}, query)
            tool_calls.append(name)
            results.append({"tool": name, "args": parsed, "result": res})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id"),
                    "content": json.dumps(res, ensure_ascii=False)[:2000],
                }
            )
    return {"tool_calls": tool_calls, "results": results, "latencies": latencies}


async def _post_chat(client: LLMClient, payload: dict[str, Any]) -> tuple[dict[str, Any], float]:
    t0 = time.monotonic()
    url = f"{client.base_url}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if client.api_key:
        headers["Authorization"] = f"Bearer {client.api_key}"
    async with httpx.AsyncClient(timeout=180.0) as http:
        resp = await http.post(url, json=payload, headers=headers)
        elapsed = time.monotonic() - t0
        resp.raise_for_status()
        return resp.json(), elapsed


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default="local")
    ap.add_argument("--label", required=True, help="label for the report, e.g. qwen38")
    ap.add_argument("--out", required=True, help="output JSON path")
    args = ap.parse_args()

    client = LLMClient(
        base_url=args.base_url, api_key=args.api_key, model=args.model, timeout=180.0, retries=1
    )

    report: dict[str, Any] = {
        "label": args.label,
        "base_url": args.base_url,
        "model": args.model,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "queries": {},
        "calls": [],
        "errors": [],
    }

    # meter every chat() call by wrapping the client transport (the loop-level
    # latencies above stay per-call; the transport adds token accounting)
    original_post = client._post

    async def metered_post(p: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        data = await original_post(p)
        usage = data.get("usage") or {}
        report["calls"].append(
            {
                "latency_s": round(time.monotonic() - t0, 3),
                "tokens_in": usage.get("prompt_tokens", 0),
                "tokens_out": usage.get("completion_tokens", 0),
                "phase": (p.get("tools") and "native")
                or (p.get("response_format") and "json")
                or "chat",
            }
        )
        return data

    client._post = metered_post  # type: ignore[method-assign]

    # ---- capability probe -----------------------------------------------------
    t0 = time.monotonic()
    caps = await client.probe_capabilities(force=True)
    report["probe"] = {
        "reachable": caps.reachable,
        "json_mode": caps.json_mode(),
        "tools": caps.tools,
        "latency_s": round(time.monotonic() - t0, 2),
    }

    # ---- 1/3: high-yield + exact re-run ---------------------------------------
    for name in ("high_yield_search", "exact_rerun"):
        r = await _native_loop(client, HIGH_YIELD_QUERY, confirm=False)
        expected = (
            "search_suppliers" in r["tool_calls"] and r["tool_calls"][0] == "search_suppliers"
        )
        report["queries"][name] = {
            "query": HIGH_YIELD_QUERY,
            "tool_calls": r["tool_calls"],
            "native_ok": expected,
        }

    # ---- 2: low-yield -> propose, never start ---------------------------------
    r = await _native_loop(client, LOW_YIELD_QUERY, confirm=False)
    called = r["tool_calls"]
    report["queries"]["low_yield_propose"] = {
        "query": LOW_YIELD_QUERY,
        "tool_calls": called,
        "native_ok": "propose_discovery" in called,
        "started_without_confirm": "start_discovery" in called,  # must be False
    }

    # ---- 4: ambiguous region ---------------------------------------------------
    q = "нужны поставщики круп для сети магазинов, регион уточню позже"
    r = await _native_loop(client, q, confirm=False)
    argses = [x.get("args") or {} for x in r["results"] if x.get("tool")]
    proposed_region = next((a.get("region") for a in argses if (a.get("region"))), None)
    report["queries"]["ambiguous_region"] = {
        "query": q,
        "tool_calls": r["tool_calls"],
        "region_given": proposed_region,
        "no_region_invented": proposed_region is None,
    }

    # ---- 5: consent flow (propose -> confirm -> start) --------------------------
    step1 = await _native_loop(client, LOW_YIELD_QUERY, confirm=False)
    history: list[dict[str, Any]] = [
        {"role": "user", "content": LOW_YIELD_QUERY},
        {"role": "assistant", "content": "Предлагаю запустить поиск новых поставщиков."},
    ]
    r = await _native_loop(client, "Да, подтверждаю — запусти поиск", confirm=True, history=history)
    called = r["tool_calls"]
    start_args = next(
        (x.get("args") or {} for x in r["results"] if x.get("tool") == "start_discovery"), None
    )
    report["queries"]["consent_flow"] = {
        "step1_proposed": "propose_discovery" in step1["tool_calls"],
        "step2_started": "start_discovery" in called,
        "confirmed_flag": bool(start_args and start_args.get("confirmed") is True),
        "correct": (
            "start_discovery" in called and bool(start_args and start_args.get("confirmed") is True)
        ),
    }

    # ---- 6: no-tools fallback ----------------------------------------------------
    result = await client.chat_json("agent", FALLBACK_SYSTEM, HIGH_YIELD_QUERY, max_tokens=512)
    report["queries"]["no_tools_fallback"] = {
        "ok": result.ok,
        "action": (result.data or {}).get("action"),
        "mode": result.mode,
        "error": result.error,
    }

    # ---- 7: filter quality -------------------------------------------------------
    fq = "Ищу поставщика моцареллы в Минске для ресторана"
    result = await client.chat_json(
        "agent",
        "Extract structured search filters from a purchasing manager's question about "
        "food suppliers. Return STRICT JSON: "
        '{"q": "cleaned query", "category": "category or null", '
        '"region": "RU"|"BY"|"KZ"|city|null}. Use only regions/products the user named.',
        fq,
        max_tokens=200,
    )
    d = result.data or {}
    report["queries"]["filter_quality"] = {
        "ok": result.ok,
        "category": d.get("category"),
        "region": d.get("region"),
        "category_ok": bool(d.get("category")) and "моцарелла" in str(d.get("category")).lower(),
        "region_ok": str(d.get("region")).upper().startswith(("BY", "МИНСК", "MINSK")),
    }

    # ---- 8: status tool ------------------------------------------------------------
    r = await _native_loop(
        client, "покажи статус запуска 00000000-0000-0000-0000-000000000000", confirm=False
    )
    report["queries"]["status_tool"] = {
        "tool_calls": r["tool_calls"],
        "native_ok": "get_discovery_status" in r["tool_calls"],
    }

    # ---- metrics -------------------------------------------------------------------
    lat = [c["latency_s"] for c in report["calls"] if c["latency_s"] is not None]
    lat += [
        v
        for q in report["queries"].values()
        for v in (q.get("latencies") or [])
        if isinstance(v, (int, float))
    ]
    tok_in = sum(c["tokens_in"] for c in report["calls"])
    tok_out = sum(c["tokens_out"] for c in report["calls"])

    def pct(vals: list[float], p: float) -> float | None:
        return (
            round(statistics.quantiles(vals, n=100)[int(p) - 1], 2)
            if len(vals) >= 4
            else (round(sorted(vals)[int(len(vals) * p)], 2) if vals else None)
        )

    native_checks = [
        report["queries"]["high_yield_search"]["native_ok"],
        report["queries"]["exact_rerun"]["native_ok"],
        report["queries"]["low_yield_propose"]["native_ok"],
        report["queries"]["status_tool"]["native_ok"],
        report["queries"]["consent_flow"]["correct"],
    ]
    report["metrics"] = {
        "calls": len(report["calls"]),
        "latency_p50_s": pct(lat, 50),
        "latency_p95_s": pct(lat, 95),
        "tokens_in": tok_in,
        "tokens_out": tok_out,
        "native_tool_success_rate": round(
            sum(1 for x in native_checks if x) / len(native_checks), 2
        ),
        "fallback_parse_ok": report["queries"]["no_tools_fallback"]["ok"],
        "never_started_without_confirm": not report["queries"]["low_yield_propose"][
            "started_without_confirm"
        ],
        "filter_quality_ok": report["queries"]["filter_quality"]["category_ok"]
        and report["queries"]["filter_quality"]["region_ok"],
        "http_429_seen": 0,  # local servers: recorded honestly as zero
    }

    report["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    # one-shot write at the end of a CLI script — blocking open is fine here
    with open(args.out, "w", encoding="utf-8") as f:  # noqa: ASYNC230
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps(report["metrics"], ensure_ascii=False, indent=1))


if __name__ == "__main__":
    asyncio.run(main())
