"""Smoke-test the configured LLM provider.

Usage (inside api container or backend venv):
    python -m app.scripts.llm_check

Sends one plain chat request and one JSON-mode request; prints provider,
base_url, model and pass/fail per capability (chat, json, tools).
"""

from __future__ import annotations

import asyncio
import json
import sys

from app.ai.client import LLMError, llm
from app.core.config import settings


async def main() -> int:
    print(f"base_url = {settings.LLM_BASE_URL}")
    print(
        f"model    = {settings.LLM_MODEL} "
        f"(extraction={settings.LLM_MODEL_EXTRACTION or '-'}, "
        f"classifier={settings.LLM_MODEL_CLASSIFIER or '-'}, "
        f"agent={settings.LLM_MODEL_AGENT or '-'})"
    )
    print(f"api_key  = {'set' if settings.LLM_API_KEY else 'EMPTY'}")

    caps = await llm.probe_capabilities(force=True)
    chat = "PASS" if caps.reachable else "FAIL"
    js = "PASS" if (caps.json_object or caps.json_schema) else "FAIL"
    tools = "PASS" if caps.tools else "FAIL"
    print(f"chat     = {chat}")
    print(f"json     = {js} (json_object={caps.json_object}, json_schema={caps.json_schema})")
    print(f"tools    = {tools}")
    if caps.detail:
        print(f"detail   = {caps.detail}")
    if caps.reachable:
        try:
            res = await llm.chat_json("agent", "Return JSON only.", 'Say hi as {"msg": "..."}')
            ok = res.ok and isinstance(res.data, dict)
            print(
                f"json round-trip = {'PASS' if ok else 'FAIL'} "
                f"(mode={res.mode}, data={json.dumps(res.data, ensure_ascii=False)[:120]})"
            )
            verdict = ok
        except LLMError as e:
            print(f"json round-trip = FAIL ({e})")
            verdict = False
    else:
        verdict = False

    print("RESULT:", "OK" if (caps.reachable and verdict) else "FAILED")
    await llm.aclose()
    return 0 if (caps.reachable and verdict) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
