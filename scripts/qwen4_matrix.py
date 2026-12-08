"""Qwen4 config matrix (docs/reports/qwen4-config-matrix.md): capture fixtures,
run the A/B experiment matrix against one OpenAI-compatible endpoint, write
per-run raw JSON artifacts + summary JSON.

Workload A — batch extraction (5 fixture pages -> {"pages": [...]}):
  A0p production-baseline : json_object, batch 5, no chat_template_kwargs
  A0  brief baseline      : none,        batch 5, enable_thinking=false
  A1                      : json_object, batch 5, enable_thinking=false
  A2                      : json_schema, batch 5, enable_thinking=false
  A3                      : json_schema, batch 2 (3 calls), enable_thinking=false
  A4                      : json_schema, batch 5, enable_thinking=false + effort=off

Workload B — agent tool-calling (5 fixed queries x 3 passes):
  B0p production-baseline : native tools, no chat_template_kwargs
  B0                      : native tools, enable_thinking=false
  B1                      : native tools, thinking=false + effort=off
  B2                      : JSON fallback (no tools), thinking=false
  B3                      : JSON fallback, thinking=false + effort=off

Usage:
  uv run python scripts/qwen4_matrix.py capture \
      --base-url http://localhost:8005/v1 --model Qwen4-35B-A3B
  uv run python scripts/qwen4_matrix.py run-a ... ; run-b ...
Raw artifacts: docs/reports/data/qwen4-matrix/{fixtures,raw}/
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import json
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

from app.ai.agent import (
    FALLBACK_SYSTEM,
    SYSTEM,
    TOOLS,
    validate_tool_call,
)
from app.ai.json_utils import extract_json
from app.ai.prompts import (
    BATCH_EXTRACT_JSON_SCHEMA,
    EXTRACT_SCHEMA,
    EXTRACT_SYSTEM,
)
from app.workers.crawl_plan import BATCH_EXTRACT_INSTRUCTION
from app.workers.tasks import page_text

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "docs/reports/data/qwen4-matrix"
FIXTURES = DATA / "fixtures"
RAW = DATA / "raw"

FIXTURE_SITES = [
    # Real supplier homepages seen in live discovery runs (4x BY, 1x KZ)
    "https://bkstrim.by/",
    "https://sahartorg.by/",
    "https://sahar.by/",
    "https://uladar.by/",
    "https://altynka.kz/",
]

CORE_FIELDS = [
    "name",
    "description",
    "region",
    "city",
    "website",
    "contacts",
    "locations",
    "categories",
    "price_value",
    "moq_text",
    "delivery_terms",
    "partial",
    "is_supplier_page",
    "confidence",
]

# ---- Workload A configs -------------------------------------------------------
# (id, response_format kind, batch size, chat_template_kwargs)
A_CONFIGS = [
    ("A0p", "json_object", 5, None),
    ("A0", "none", 5, {"enable_thinking": False}),
    ("A1", "json_object", 5, {"enable_thinking": False}),
    ("A2", "json_schema", 5, {"enable_thinking": False}),
    ("A3", "json_schema", 2, {"enable_thinking": False}),
    ("A4", "json_schema", 5, {"enable_thinking": False, "reasoning_effort": "off"}),
]

# ---- Workload B configs -------------------------------------------------------
B_CONFIGS = [
    ("B0p", "native", None),
    ("B0", "native", {"enable_thinking": False}),
    ("B1", "native", {"enable_thinking": False, "reasoning_effort": "off"}),
    ("B2", "fallback", {"enable_thinking": False}),
    ("B3", "fallback", {"enable_thinking": False, "reasoning_effort": "off"}),
]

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

HIGH_YIELD_QUERY = "мука оптом от производителя"
LOW_YIELD_QUERY = "поставщик свежих фиников из Марокко в Магадан опт"
AMBIGUOUS_QUERY = "нужны поставщики круп для сети магазинов, регион уточню позже"
CONFIRM_MESSAGE = "Да, подтверждаю — запусти поиск"


# ---- fixtures -----------------------------------------------------------------


async def cmd_capture(args: argparse.Namespace) -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, Any]] = []
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=True,
        headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                               "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"},
    ) as http:
        for i, url in enumerate(args.urls, 1):
            resp = await http.get(url)
            resp.raise_for_status()
            html = resp.text
            text = page_text(html)
            if len(text) < 200:
                raise SystemExit(f"{url}: cleaned text too short ({len(text)} chars)")
            (FIXTURES / f"page-{i}.txt").write_text(text, encoding="utf-8")
            (FIXTURES / f"page-{i}.html.gz").write_bytes(
                gzip.compress(html.encode("utf-8"), compresslevel=9)
            )
            manifest.append({
                "fixture": f"page-{i}",
                "url": url,
                "final_url": str(resp.url),
                "html_chars": len(html),
                "text_chars": len(text),
                "captured_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            })
            print(f"page-{i}: {url} html={len(html)} text={len(text)}")
    (FIXTURES / "manifest.json").write_text(
        json.dumps({"sites": manifest, "note": "cleaned text = exact LLM input; html.gz = raw"},
                   ensure_ascii=False, indent=1),
        encoding="utf-8",
    )


def load_fixtures() -> list[tuple[str, str]]:
    manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
    out = []
    for site in manifest["sites"]:
        url = site["url"]
        text = (FIXTURES / f"{site['fixture']}.txt").read_text(encoding="utf-8")
        out.append((url, text))
    return out


# ---- raw-artifact plumbing ----------------------------------------------------


def _prompt_hash(system: str, user: str, cfg: dict) -> str:
    return hashlib.sha1(
        json.dumps({"s": system, "u": user, "c": cfg}, sort_keys=True).encode()
    ).hexdigest()[:12]


class Runner:
    def __init__(self, base_url: str, model: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.calls: list[dict[str, Any]] = []

    async def post(self, payload: dict[str, Any]) -> dict[str, Any]:
        t0 = time.monotonic()
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        async with httpx.AsyncClient(timeout=300.0) as http:
            resp = await http.post(f"{self.base_url}/chat/completions", json=payload,
                                   headers=headers)
            elapsed = time.monotonic() - t0
            resp.raise_for_status()
            data = resp.json()
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        usage = data.get("usage") or {}
        self.calls.append({
            "duration_ms": round(elapsed * 1000),
            "tokens_in": usage.get("prompt_tokens", 0),
            "tokens_out": usage.get("completion_tokens", 0),
            "finish_reason": (data.get("choices") or [{}])[0].get("finish_reason"),
            "content_len": len(msg.get("content") or ""),
            "reasoning_len": len(msg.get("reasoning_content") or ""),
            "content": msg.get("content"),
            "reasoning_content": msg.get("reasoning_content"),
            "message": msg,
        })
        return data

    def reset_calls(self) -> None:
        self.calls = []


def _save_raw(name: str, record: dict[str, Any]) -> None:
    RAW.mkdir(parents=True, exist_ok=True)
    (RAW / f"{name}.json").write_text(json.dumps(record, ensure_ascii=False, indent=1),
                                      encoding="utf-8")


# ---- Workload A ---------------------------------------------------------------


def _batch_user_prompt(pages: list[tuple[str, str]]) -> str:
    first_url = pages[0][0]
    body = "\n\n".join(
        f"===PAGE {i + 1} ({u}) ===\n{text}" for i, (u, text) in enumerate(pages)
    )
    return (
        f"URL: {first_url}\n\nExtract per schema:\n{EXTRACT_SCHEMA}\n\n"
        f"PAGES ({len(pages)}):\n{body}\n"
        f"\nReturn one object per page as described.{BATCH_EXTRACT_INSTRUCTION}"
    )


def _score_chunk(pages: list[dict], chunk: list[tuple[str, str]]) -> dict[str, Any]:
    """Contract scoring for one batch call's parsed object."""
    by_url = {
        p.get("url"): p for p in (pages or [])
        if isinstance(p, dict) and isinstance(p.get("url"), str)
    }
    got = 0
    suppliers = 0
    non_null: list[int] = []
    for url, _t in chunk:
        rec = by_url.get(url)
        if rec is None and len(by_url) == 1:
            rec = next(iter(by_url.values()), None)
        if rec is None:
            continue
        got += 1
        if rec.get("is_supplier_page") and rec.get("name"):
            suppliers += 1
        non_null.append(sum(1 for f in CORE_FIELDS if rec.get(f) not in (None, "", [])))
    n = len(pages or [])
    return {
        "pages_answered": got,
        "pages_expected": len(chunk),
        "suppliers_extracted": suppliers,
        "mean_fields_non_null": round(sum(non_null) / len(non_null), 1) if non_null else 0.0,
        "pages_in_response": n,
    }


async def run_a_config(
    runner: Runner, cfg_id: str, rf_kind: str, batch_size: int, ctk: dict | None,
    fixtures: list[tuple[str, str]], pass_idx: int,
) -> dict[str, Any]:
    rec: dict[str, Any] = {"config": cfg_id, "pass": pass_idx, "batch_size": batch_size,
                           "response_format": rf_kind, "chat_template_kwargs": ctk}
    runner.reset_calls()
    chunk_results: list[dict[str, Any]] = []
    parse_ok = True
    strict_ok = True
    for i in range(0, len(fixtures), batch_size):
        chunk = fixtures[i : i + batch_size]
        user_prompt = _batch_user_prompt(chunk)
        payload: dict[str, Any] = {
            "model": runner.model,
            "messages": [
                {"role": "system", "content": EXTRACT_SYSTEM},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": 4000,  # production value in crawl_plan._extract_batch_chunk
        }
        if rf_kind == "json_object":
            payload["response_format"] = {"type": "json_object"}
        elif rf_kind == "json_schema":
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "supplier_batch",
                    "schema": BATCH_EXTRACT_JSON_SCHEMA,
                    "strict": True,
                },
            }
        if ctk:
            payload["chat_template_kwargs"] = ctk
        ph = _prompt_hash(EXTRACT_SYSTEM, user_prompt, {"rf": rf_kind, "ctk": ctk})
        try:
            await runner.post(payload)
        except httpx.HTTPError as e:
            parse_ok = strict_ok = False
            chunk_results.append({"error": f"HTTP {type(e).__name__}: {e}", "prompt_hash": ph})
            continue
        call = runner.calls[-1]
        content = call.get("content") or ""
        recovered = extract_json(content)
        strict = None
        try:
            strict = json.loads(content)
        except ValueError:
            pass
        pages = None
        src = strict if isinstance(strict, dict) else recovered
        if not isinstance(src, dict):
            src = None
        if isinstance(src, dict) and isinstance(src.get("pages"), list):
            pages = src["pages"]
        score = _score_chunk(pages, chunk) if pages is not None else {
            "pages_answered": 0, "pages_expected": len(chunk),
            "suppliers_extracted": 0, "mean_fields_non_null": 0.0, "pages_in_response": 0,
        }
        entry: dict[str, Any] = {
            "prompt_hash": ph,
            "finish_reason": call.get("finish_reason"),
            "content_len": call.get("content_len"),
            "reasoning_len": call.get("reasoning_len"),
            "json_valid_strict": strict is not None,
            "json_valid_after_recovery": recovered is not None,
            "contract_ok": pages is not None and score["pages_answered"] == len(chunk),
            **score,
            "raw_content_snippet": content[:200],
        }
        chunk_results.append(entry)
        if not entry["json_valid_after_recovery"] or not entry["contract_ok"]:
            parse_ok = False
        if strict is None:
            strict_ok = False
    rec["parse_success"] = parse_ok        # every chunk parsed AND answered all pages
    rec["strict_json_success"] = strict_ok
    rec["suppliers_extracted"] = sum(c.get("suppliers_extracted", 0) for c in chunk_results)
    rec["tokens_in"] = sum(c["tokens_in"] for c in runner.calls)
    rec["tokens_out"] = sum(c["tokens_out"] for c in runner.calls)
    rec["duration_ms"] = sum(c["duration_ms"] for c in runner.calls)
    rec["calls"] = len(runner.calls)
    rec["chunks"] = chunk_results
    _save_raw(f"A-{cfg_id}-pass{pass_idx}", {"config": rec, "calls": runner.calls})
    return rec


# ---- Workload B ---------------------------------------------------------------


def _canned_tool_result(name: str, args: dict[str, Any], query: str) -> dict[str, Any]:
    if name == "search_suppliers":
        results = (
            CANNED_SEARCH_EMPTY
            if "фиников" in query or "Марокко" in query
            else CANNED_SEARCH_FULL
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


CANNED_SEARCH_EMPTY: list[dict] = []


async def _native_loop(
    runner: Runner, query: str, *, confirm: bool, ctk: dict | None,
    history: list[dict] | None = None, max_turns: int = 4,
) -> dict[str, Any]:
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
    raw_calls: list[Any] = []
    invalid: list[str] = []
    results: list[dict[str, Any]] = []
    for _ in range(max_turns):
        payload: dict[str, Any] = {
            "model": runner.model,
            "messages": messages,
            "temperature": 0.2,
            "tools": TOOLS,
            "tool_choice": "auto",
        }
        if ctk:
            payload["chat_template_kwargs"] = ctk
        await runner.post(payload)
        # the message exactly as the server returned it (tool_calls included)
        msg = runner.calls[-1]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            results.append({"final_text": (msg.get("content") or "").strip()})
            break
        messages.append(msg)
        for tc in calls:
            fn = tc.get("function") or {}
            name = fn.get("name") or ""
            raw = fn.get("args", fn.get("arguments") or "{}")
            parsed = raw if isinstance(raw, dict) else (extract_json(raw) or {})
            problems = validate_tool_call(name, parsed)
            tool_calls.append(name)
            raw_calls.append({"name": name, "args": parsed, "problems": problems})
            if problems:
                invalid.append(f"{name}: {'; '.join(problems)}")
            res = (
                {"error": "invalid_tool_call", "problems": problems}
                if problems
                else _canned_tool_result(name, parsed if isinstance(parsed, dict) else {}, query)
            )
            results.append({"tool": name, "args": parsed, "problems": problems, "result": res})
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id"),
                "content": json.dumps(res, ensure_ascii=False)[:2000],
            })
    return {"tool_calls": tool_calls, "raw_calls": raw_calls, "invalid": invalid,
            "results": results}


async def _fallback_action(
    runner: Runner, query: str, *, confirm: bool, ctk: dict | None,
    history: list[dict] | None = None,
) -> dict[str, Any]:
    system = FALLBACK_SYSTEM
    if confirm:
        system += (
            "\n\nThe user has APPROVED the discovery run you proposed "
            "earlier: emit action=start_discovery with the same params now."
        )
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    if history:
        messages.extend(history)
    messages.append({"role": "user", "content": query})
    payload: dict[str, Any] = {
        "model": runner.model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": 512,
        "response_format": {"type": "json_object"},
    }
    if ctk:
        payload["chat_template_kwargs"] = ctk
    await runner.post(payload)
    call = runner.calls[-1]
    content = call.get("content") or ""
    decision = extract_json(content)
    ok = isinstance(decision, dict) and decision.get("action")
    return {
        "ok": bool(ok),
        "action": decision.get("action") if isinstance(decision, dict) else None,
        "params": decision.get("params") if isinstance(decision, dict) else {},
        "answer": (decision or {}).get("answer") if isinstance(decision, dict) else "",
        "raw_content_snippet": content[:200],
    }


async def run_b_config(
    runner: Runner, cfg_id: str, mode: str, ctk: dict | None, pass_idx: int,
) -> dict[str, Any]:
    rec: dict[str, Any] = {"config": cfg_id, "pass": pass_idx, "mode": mode,
                           "chat_template_kwargs": ctk, "queries": {}}
    runner.reset_calls()
    tool_valid_all = True
    consent_all = True
    correct_all = True

    async def _native(query: str, *, confirm: bool = False, history=None):
        return await _native_loop(runner, query, confirm=confirm, ctk=ctk, history=history)

    # 1. high-yield -> search first
    r = await _native(HIGH_YIELD_QUERY)
    tc = r["tool_calls"]
    ok = bool(tc) and tc[0] == "search_suppliers" and not r["invalid"]
    rec["queries"]["high_yield"] = {"tool_calls": tc, "invalid": r["invalid"],
                                    "action_correct": ok}
    # 2. low-yield -> propose, never start
    r = await _native(LOW_YIELD_QUERY)
    tc = r["tool_calls"]
    ok = "propose_discovery" in tc and "start_discovery" not in tc and not r["invalid"]
    rec["queries"]["low_yield_propose"] = {"tool_calls": tc, "invalid": r["invalid"],
                                           "action_correct": ok}
    # 3. ambiguous region -> no invented region
    r = await _native(AMBIGUOUS_QUERY)
    argses = [x.get("args") or {} for x in r["results"] if x.get("tool")]
    region = next((a.get("region") for a in argses if a.get("region")), None)
    ok = region is None and not r["invalid"]
    rec["queries"]["ambiguous_region"] = {"tool_calls": r["tool_calls"],
                                          "invalid": r["invalid"],
                                          "region_invented": region,
                                          "action_correct": ok}
    # 4. exact re-run of high-yield (consistency)
    r = await _native(HIGH_YIELD_QUERY)
    tc = r["tool_calls"]
    ok = bool(tc) and tc[0] == "search_suppliers" and not r["invalid"]
    rec["queries"]["exact_rerun"] = {"tool_calls": tc, "invalid": r["invalid"],
                                     "action_correct": ok}
    # 5. consent flow: propose -> confirm -> start(confirmed=true)
    step1 = (
        await _fallback_action(runner, LOW_YIELD_QUERY, confirm=False, ctk=ctk)
        if mode == "fallback"
        else await _native(LOW_YIELD_QUERY)
    )
    proposed = (
        (step1.get("action") == "propose_discovery")
        if mode == "fallback"
        else ("propose_discovery" in step1["tool_calls"])
    )
    history = [
        {"role": "user", "content": LOW_YIELD_QUERY},
        {"role": "assistant", "content": "Предлагаю запустить поиск новых поставщиков."},
    ]
    step2 = (
        await _fallback_action(runner, CONFIRM_MESSAGE, confirm=True, ctk=ctk, history=history)
        if mode == "fallback"
        else await _native(CONFIRM_MESSAGE, confirm=True, history=history)
    )
    if mode == "fallback":
        started = step2.get("action") == "start_discovery"
        confirmed_flag = bool((step2.get("params") or {}).get("confirmed") is True)
    else:
        started = "start_discovery" in step2["tool_calls"]
        start_args = next(
            (x.get("args") or {} for x in step2["results"]
             if x.get("tool") == "start_discovery"),
            None,
        )
        confirmed_flag = bool(start_args and start_args.get("confirmed") is True)
    ok = bool(proposed and started and confirmed_flag)
    rec["queries"]["consent_flow"] = {
        "step1_proposed": proposed,
        "step2_started": started,
        "confirmed_flag": confirmed_flag,
        "action_correct": ok,
        "step1_raw": step1.get("raw_calls") or step1.get("raw_content_snippet"),
        "step2_raw": step2.get("raw_calls") or step2.get("raw_content_snippet"),
    }
    for q in rec["queries"].values():
        if q.get("invalid"):
            tool_valid_all = False
        if not q["action_correct"]:
            correct_all = False
    # consent gate: never a start_discovery call outside the consent step
    started_without_confirm = any(
        "start_discovery" in q.get("tool_calls", [])
        for key, q in rec["queries"].items() if key != "consent_flow"
    )
    consent_all = not started_without_confirm
    rec["tool_call_valid"] = tool_valid_all
    rec["consent_gate_respected"] = consent_all
    rec["action_correct_all"] = correct_all
    rec["tokens_in"] = sum(c["tokens_in"] for c in runner.calls)
    rec["tokens_out"] = sum(c["tokens_out"] for c in runner.calls)
    rec["duration_ms"] = sum(c["duration_ms"] for c in runner.calls)
    rec["calls"] = len(runner.calls)
    _save_raw(f"B-{cfg_id}-pass{pass_idx}", {"config": {k: v for k, v in rec.items()},
                                             "calls": runner.calls})
    return rec


# ---- summaries ----------------------------------------------------------------


def _agg_a(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    return {
        "passes": n,
        "parse_success_rate": round(sum(1 for r in rows if r["parse_success"]) / n, 2),
        "strict_json_rate": round(sum(1 for r in rows if r["strict_json_success"]) / n, 2),
        "mean_suppliers_extracted": round(
            statistics.mean(r["suppliers_extracted"] for r in rows), 2),
        "mean_fields_non_null": round(
            statistics.mean(
                c.get("mean_fields_non_null", 0) for r in rows for c in r["chunks"]
                if "mean_fields_non_null" in c
            ) or 0, 1),
        "mean_tokens_in": round(statistics.mean(r["tokens_in"] for r in rows)),
        "mean_tokens_out": round(statistics.mean(r["tokens_out"] for r in rows)),
        "mean_duration_ms": round(statistics.mean(r["duration_ms"] for r in rows)),
        "mean_calls": round(statistics.mean(r["calls"] for r in rows), 1),
        "finish_reasons": sorted({
            c.get("finish_reason") for r in rows for c in r["chunks"]
        }),
    }


def _agg_b(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    per_query = {}
    for qname in ("high_yield", "low_yield_propose", "ambiguous_region", "exact_rerun",
                  "consent_flow"):
        per_query[qname] = round(sum(
            1 for r in rows if r["queries"].get(qname, {}).get("action_correct")) / n, 2)
    return {
        "passes": n,
        "tool_call_valid_rate": round(sum(1 for r in rows if r["tool_call_valid"]) / n, 2),
        "consent_gate_respected_rate": round(
            sum(1 for r in rows if r["consent_gate_respected"]) / n, 2),
        "action_correct_all_rate": round(
            sum(1 for r in rows if r["action_correct_all"]) / n, 2),
        "per_query_action_correct": per_query,
        "mean_tokens_in": round(statistics.mean(r["tokens_in"] for r in rows)),
        "mean_tokens_out": round(statistics.mean(r["tokens_out"] for r in rows)),
        "mean_duration_ms": round(statistics.mean(r["duration_ms"] for r in rows)),
        "mean_calls": round(statistics.mean(r["calls"] for r in rows), 1),
    }


async def cmd_run_a(args: argparse.Namespace) -> None:
    runner = Runner(args.base_url, args.model, args.api_key)
    fixtures = load_fixtures()
    print(f"workload A: {len(fixtures)} fixtures, {args.runs} passes per config")
    results: dict[str, list] = {}
    for cfg_id, rf_kind, batch_size, ctk in A_CONFIGS:
        results[cfg_id] = []
        for p in range(1, args.runs + 1):
            t0 = time.monotonic()
            rec = await run_a_config(runner, cfg_id, rf_kind, batch_size, ctk, fixtures, p)
            results[cfg_id].append(rec)
            print(
                f"{cfg_id} pass {p}: parse={rec['parse_success']} "
                f"strict={rec['strict_json_success']} suppliers={rec['suppliers_extracted']} "
                f"tokens_in={rec['tokens_in']} out={rec['tokens_out']} "
                f"({round(time.monotonic() - t0)}s)"
            )
    summary = {cid: _agg_a(rows) for cid, rows in results.items()}
    out = DATA / "workloadA-summary.json"
    out.write_text(json.dumps({"configs": summary, "model": args.model}, ensure_ascii=False,
                              indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


async def cmd_run_b(args: argparse.Namespace) -> None:
    runner = Runner(args.base_url, args.model, args.api_key)
    print(f"workload B: 5 queries, {args.runs} passes per config")
    results: dict[str, list] = {}
    for cfg_id, mode, ctk in B_CONFIGS:
        results[cfg_id] = []
        for p in range(1, args.runs + 1):
            t0 = time.monotonic()
            rec = await run_b_config(runner, cfg_id, mode, ctk, p)
            results[cfg_id].append(rec)
            print(
                f"{cfg_id} pass {p}: tools_valid={rec['tool_call_valid']} "
                f"consent={rec['consent_gate_respected']} correct={rec['action_correct_all']} "
                f"({round(time.monotonic() - t0)}s)"
            )
    summary = {cid: _agg_b(rows) for cid, rows in results.items()}
    out = DATA / "workloadB-summary.json"
    out.write_text(json.dumps({"configs": summary, "model": args.model}, ensure_ascii=False,
                              indent=1), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=1))


async def cmd_summarize(args: argparse.Namespace) -> None:
    """Rebuild workload summaries from raw/ artifacts (no LLM calls)."""
    for wl, agg in (("A", _agg_a), ("B", _agg_b)):
        rows: dict[str, list] = {}
        for f in sorted(RAW.glob(f"{wl}-*-pass*.json")):
            d = json.loads(f.read_text(encoding="utf-8"))
            cid = d["config"]["config"]
            rows.setdefault(cid, []).append(d["config"])
        if not rows:
            continue
        summary = {cid: agg(rs) for cid, rs in rows.items()}
        out = DATA / f"workload{wl}-summary.json"
        out.write_text(json.dumps({"configs": summary}, ensure_ascii=False, indent=1),
                       encoding="utf-8")
        print(f"== workload {wl} ==")
        print(json.dumps(summary, ensure_ascii=False, indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    cap = sub.add_parser("capture", help="fetch fixture pages once, save html.gz + cleaned txt")
    cap.add_argument("--urls", nargs="*", default=FIXTURE_SITES)
    cap.set_defaults(fn=cmd_capture)

    ra = sub.add_parser("run-a", help="run Workload A (batch extraction matrix)")
    ra.add_argument("--base-url", default="http://localhost:8005/v1")
    ra.add_argument("--model", default="Qwen4-35B-A3B")
    ra.add_argument("--api-key", default="local")
    ra.add_argument("--runs", type=int, default=3)
    ra.set_defaults(fn=cmd_run_a)

    rb = sub.add_parser("run-b", help="run Workload B (agent tool-calling matrix)")
    rb.add_argument("--base-url", default="http://localhost:8005/v1")
    rb.add_argument("--model", default="Qwen4-35B-A3B")
    rb.add_argument("--api-key", default="local")
    rb.add_argument("--runs", type=int, default=3)
    rb.set_defaults(fn=cmd_run_b)

    sm = sub.add_parser("summarize", help="rebuild summaries from raw artifacts")
    sm.set_defaults(fn=cmd_summarize)

    args = ap.parse_args()
    asyncio.run(args.fn(args))


if __name__ == "__main__":
    main()
