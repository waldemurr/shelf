"""Tolerant JSON extraction from LLM text output.

LLMs wrap JSON in markdown fences, prefix it with prose, or emit trailing
commentary. This module never raises: it returns the parsed object or None.
"""

from __future__ import annotations

import json
from typing import Any


def extract_json(text: str | None) -> Any | None:
    """Best-effort parse of a JSON value from free-form LLM output."""
    if not text:
        return None
    candidates: list[str] = [text.strip()]

    # Strip markdown/code fences if present.
    if "```" in text:
        for chunk in text.split("```"):
            chunk = chunk.strip()
            if chunk.startswith("json"):
                chunk = chunk[4:].strip()
            if chunk:
                candidates.append(chunk)

    # Take the span from the first '{' or '[' to the matching last one.
    for open_ch, close_ch in (("{", "}"), ("[", "]")):
        first, last = text.find(open_ch), text.rfind(close_ch)
        if first != -1 and last > first:
            candidates.append(text[first : last + 1])

    for cand in candidates:
        try:
            return json.loads(cand)
        except (json.JSONDecodeError, ValueError):
            continue
    return None
