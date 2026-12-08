"""Provider-agnostic LLM client for any OpenAI-compatible Chat Completions endpoint.

Contract: configuration is a base URL, an API key, and a model name. The endpoint
is treated as opaque standard OpenAI wire format; no provider-specific headers,
URLs, or extras are sent. Capabilities (json_object / json_schema / tools) are
probed once and cached, with manual overrides via settings.
"""

from __future__ import annotations

import asyncio
import contextvars
import ipaddress
import logging
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.ai.json_utils import extract_json
from app.core.config import settings

logger = logging.getLogger(__name__)

TASK_MODEL_KEYS = {
    "extraction": "LLM_MODEL_EXTRACTION",
    "classifier": "LLM_MODEL_CLASSIFIER",
    "rationale": "LLM_MODEL_RATIONALE",
    "agent": "LLM_MODEL_AGENT",
}


# ---- per-run usage accounting ------------------------------------------------


@dataclass
class LLMUsage:
    """Accumulated LLM usage for one logical run (e.g. a discovery run)."""

    calls: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    errors: int = 0
    detail: dict[str, int] = field(default_factory=dict)  # per-task call counts

    def as_dict(self) -> dict[str, Any]:
        return {
            "calls": self.calls,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "errors": self.errors,
            "calls_by_task": dict(self.detail),
        }


_usage_var: contextvars.ContextVar[LLMUsage | None] = contextvars.ContextVar(
    "llm_usage",
    default=None,
)


def start_usage_tracking() -> LLMUsage:
    """Begin counting LLM calls in the current context; returns the accumulator.

    The worker resets this at run start and reads it at run end, so counters
    never leak across runs.
    """
    usage = LLMUsage()
    _usage_var.set(usage)
    return usage


def stop_usage_tracking() -> dict[str, Any] | None:
    """Stop tracking and return the accumulated usage dict (or None)."""
    usage = _usage_var.get()
    _usage_var.set(None)
    return usage.as_dict() if usage else None


def current_usage() -> LLMUsage | None:
    return _usage_var.get()


# ---- typed errors ----------------------------------------------------------


class LLMConfigError(RuntimeError):
    """Configuration is missing or contradictory (fail fast, actionable message)."""


class LLMError(RuntimeError):
    """Base class for runtime LLM failures."""


class LLMAuthError(LLMError):
    """401/403 — never retried."""


class LLMRateLimitError(LLMError):
    """429 — retried with backoff."""


class LLMServerError(LLMError):
    """5xx — retried with backoff."""


class LLMTimeoutError(LLMError):
    """Request timed out — retried with backoff."""


class LLMMalformedResponseError(LLMError):
    """Response was not valid OpenAI Chat Completions shape."""


@dataclass
class JSONResult:
    """Outcome of a structured-output call; callers log `error` when ok is False."""

    ok: bool
    data: dict[str, Any]
    error: str | None = None
    mode: str = "json_object"  # json_schema | json_object | plain


@dataclass
class Capabilities:
    reachable: bool = False
    json_object: bool = False
    json_schema: bool = False
    tools: bool = False
    detail: str = ""

    def json_mode(self) -> str:
        if self.json_schema:
            return "json_schema"
        if self.json_object:
            return "json_object"
        return "plain"


# ---- host classification ---------------------------------------------------


def is_local_host(base_url: str) -> bool:
    """True when the endpoint is local/private, so an empty API key is allowed."""
    host = (urlsplit(base_url).hostname or "").lower()
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    if host == "::1" or host.count(":") > 1:  # bare IPv6
        return True
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return True  # docker service name / hostname without dots


def validate_llm_config() -> None:
    """Raise LLMConfigError with an actionable message if config is unusable."""
    if not settings.LLM_BASE_URL:
        raise LLMConfigError(
            "LLM_BASE_URL is not set. Point it at any OpenAI-compatible endpoint, "
            "e.g. https://openrouter.ai/api/v1 or http://host.docker.internal:8006/v1"
        )
    if not settings.LLM_MODEL:
        raise LLMConfigError(
            "LLM_MODEL is not set. Set the model name served by your endpoint "
            "(see LLM_MODEL_<TASK> overrides for per-task models)."
        )
    if not settings.LLM_API_KEY and not is_local_host(settings.LLM_BASE_URL):
        raise LLMConfigError(
            f"LLM_API_KEY is empty but LLM_BASE_URL={settings.LLM_BASE_URL} looks "
            "non-local. Set a real key, or use a dummy key for local servers."
        )
    if settings.LLM_SUPPORTS_TOOLS not in {"auto", "true", "false"}:
        raise LLMConfigError("LLM_SUPPORTS_TOOLS must be auto|true|false")
    if settings.LLM_SUPPORTS_JSON_SCHEMA not in {"auto", "true", "false"}:
        raise LLMConfigError("LLM_SUPPORTS_JSON_SCHEMA must be auto|true|false")


def resolve_model(task: str) -> str:
    """LLM_MODEL_<TASK> -> LLM_MODEL; fail fast if neither is set."""
    if task in TASK_MODEL_KEYS and getattr(settings, TASK_MODEL_KEYS[task]):
        return getattr(settings, TASK_MODEL_KEYS[task])
    if settings.LLM_MODEL:
        return settings.LLM_MODEL
    raise LLMConfigError(
        f"No model configured for task '{task}': set LLM_MODEL or {TASK_MODEL_KEYS.get(task, 'an override')}"
    )


def _tri(flag: str | None) -> bool | None:
    if flag == "true":
        return True
    if flag == "false":
        return False
    return None  # auto


class LLMClient:
    """Single async client for the whole app. Any OpenAI-compatible server works."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float | None = None,
        retries: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (base_url if base_url is not None else settings.LLM_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.LLM_API_KEY
        self.model = model if model is not None else settings.LLM_MODEL
        self.timeout = timeout if timeout is not None else settings.LLM_TIMEOUT_SECONDS
        self.retries = retries if retries is not None else settings.LLM_MAX_RETRIES
        self._http = http_client
        self._caps: Capabilities | None = None
        self._probe_lock = asyncio.Lock()

    # -- transport -----------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                timeout=httpx.Timeout(self.timeout, connect=10.0),
            )
        return self._http

    def _headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["Authorization"] = f"Bearer {self.api_key}"
        return h

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        """POST /chat/completions with retries for transient failures only."""
        if not self.base_url or not settings.LLM_MODEL:
            validate_llm_config()
        url = f"{self.base_url}/chat/completions"
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                resp = await self._client().post(url, json=payload, headers=self._headers())
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last_err = LLMTimeoutError(f"LLM request failed: {type(e).__name__}: {e}")
            else:
                if resp.status_code in (401, 403):
                    raise LLMAuthError(
                        f"LLM endpoint rejected credentials ({resp.status_code}). Check LLM_API_KEY."
                    )
                if resp.status_code == 429:
                    last_err = LLMRateLimitError(f"LLM rate limited (429): {resp.text[:200]}")
                elif resp.status_code >= 500:
                    last_err = LLMServerError(
                        f"LLM server error {resp.status_code}: {resp.text[:200]}"
                    )
                elif resp.status_code >= 400:
                    # 4xx (bad model, unsupported param, ...) is not retryable.
                    raise LLMError(f"LLM request rejected {resp.status_code}: {resp.text[:300]}")
                else:
                    try:
                        data = resp.json()
                    except ValueError as e:
                        raise LLMMalformedResponseError(f"LLM returned non-JSON body: {e}") from e
                    self._tally_usage(data)
                    return data
            if attempt < self.retries:
                await asyncio.sleep(0.5 * (2**attempt))
        assert last_err is not None
        raise last_err

    def _tally_usage(self, data: dict[str, Any]) -> None:
        """Add one call + token counts to the active per-run accumulator, if any."""
        usage = current_usage()
        if usage is None:
            return
        usage.calls += 1
        tokens = data.get("usage") or {}
        usage.tokens_in += int(tokens.get("prompt_tokens") or 0)
        usage.tokens_out += int(tokens.get("completion_tokens") or 0)

    def _tally_task(self, task: str) -> None:
        usage = current_usage()
        if usage is not None:
            usage.detail[task] = usage.detail.get(task, 0) + 1

    @staticmethod
    def _message(data: dict[str, Any]) -> dict[str, Any]:
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as e:
            raise LLMMalformedResponseError(f"Unexpected LLM response shape: {data!r}") from e
        return msg if isinstance(msg, dict) else {}

    # -- public API ------------------------------------------------------------

    async def chat(
        self,
        messages: list[dict[str, Any]],
        model: str,
        *,
        temperature: float = 0.2,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str | dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """One Chat Completions call; returns the assistant message dict."""
        payload: dict[str, Any] = {"model": model, "messages": messages, "temperature": temperature}
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if response_format is not None:
            payload["response_format"] = response_format
        if tools is not None:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        data = await self._post(payload)
        return self._message(data)

    async def chat_text(self, task: str, system: str, user: str, max_tokens: int = 300) -> str:
        self._tally_task(task)
        msg = await self.chat(
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            resolve_model(task),
            temperature=0.2,
            max_tokens=max_tokens,
        )
        return (msg.get("content") or "").strip()

    async def chat_json(
        self,
        task: str,
        system: str,
        user: str,
        schema: dict[str, Any] | None = None,
        max_tokens: int = 1024,
    ) -> JSONResult:
        """Structured output with graceful degradation; never raises on bad output."""
        self._tally_task(task)
        model = resolve_model(task)
        caps = await self.probe_capabilities()
        mode = caps.json_mode()
        instruction = ""
        response_format: dict[str, Any] | None = None

        if mode == "json_schema" and not schema:
            mode = "json_object" if caps.json_object else "plain"

        if mode == "json_schema" and schema:
            response_format = {
                "type": "json_schema",
                "json_schema": {"name": "response", "schema": schema, "strict": True},
            }
            try:
                msg = await self.chat(
                    [{"role": "system", "content": system}, {"role": "user", "content": user}],
                    model,
                    temperature=0.1,
                    max_tokens=max_tokens,
                    response_format=response_format,
                )
                return self._parse_json_message(msg, mode)
            except LLMError as e:
                logger.info("json_schema rejected by provider (%s); falling back", e)
                mode = "json_object" if caps.json_object else "plain"

        if mode == "json_object":
            response_format = {"type": "json_object"}
        if mode == "plain":
            instruction = (
                " Respond with ONLY a single valid JSON object and nothing else — "
                "no markdown, no prose."
            )

        messages = [
            {"role": "system", "content": system + instruction},
            {"role": "user", "content": user},
        ]
        try:
            msg = await self.chat(
                messages,
                model,
                temperature=0.1,
                max_tokens=max_tokens,
                response_format=response_format,
            )
        except LLMError as e:
            logger.error("chat_json failed task=%s model=%s: %s", task, model, e)
            return JSONResult(ok=False, data={}, error=str(e), mode=mode)
        return self._parse_json_message(msg, mode)

    def _parse_json_message(self, msg: dict[str, Any], mode: str) -> JSONResult:
        content = msg.get("content")
        parsed = extract_json(content if isinstance(content, str) else None)
        if not isinstance(parsed, dict):
            logger.error("LLM returned unparseable JSON (mode=%s): %.200r", mode, content)
            return JSONResult(
                ok=False, data={}, error="malformed or non-JSON LLM output", mode=mode
            )
        return JSONResult(ok=True, data=parsed, mode=mode)

    # -- capability probing ------------------------------------------------------

    async def probe_capabilities(self, force: bool = False) -> Capabilities:
        """Probe once, cache. Non-fatal: an unreachable LLM just means caps off."""
        if self._caps is not None and not force:
            return self._caps
        async with self._probe_lock:
            if self._caps is not None and not force:
                return self._caps
            caps = Capabilities()
            tools_override = _tri(settings.LLM_SUPPORTS_TOOLS)
            schema_override = _tri(settings.LLM_SUPPORTS_JSON_SCHEMA)

            try:
                model = self.model or resolve_model("agent")
            except LLMConfigError:
                model = "probe"

            ping = [{"role": "user", "content": "ping"}]
            try:
                await self.chat(ping, model, max_tokens=1)
                caps.reachable = True
            except LLMError as e:
                caps.detail = f"unreachable: {e}"
                logger.warning("LLM probe failed: %s", e)
                if tools_override is not None:
                    caps.tools = tools_override
                if schema_override is not None:
                    caps.json_schema = schema_override
                self._caps = caps
                return caps

            caps.json_object = await self._probe_response_format("json_object", model)
            caps.json_schema = (
                schema_override
                if schema_override is not None
                else await self._probe_response_format("json_schema", model)
            )
            caps.tools = (
                tools_override if tools_override is not None else await self._probe_tools(model)
            )
            self._caps = caps
            logger.info(
                "LLM provider ready: base_url=%s model=%s json=%s tools=%s",
                self.base_url,
                model,
                caps.json_mode(),
                caps.tools,
            )
            return caps

    async def _probe_response_format(self, kind: str, model: str) -> bool:
        rf = (
            {"type": "json_object"}
            if kind == "json_object"
            else {
                "type": "json_schema",
                "json_schema": {
                    "name": "probe",
                    "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
                    "strict": True,
                },
            }
        )
        try:
            await self._probe_call(rf, model)
            return True
        except LLMError:
            return False

    async def _probe_tools(self, model: str) -> bool:
        try:
            await self._probe_call(
                None,
                model,
                tools=[
                    {
                        "type": "function",
                        "function": {
                            "name": "noop",
                            "description": "probe",
                            "parameters": {"type": "object", "properties": {}},
                        },
                    }
                ],
            )
            return True
        except LLMError:
            return False

    async def _probe_call(
        self,
        response_format: dict[str, Any] | None,
        model: str,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": "ping"}],
            "max_tokens": 1,
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        data = await self._post(payload)
        return self._message(data)


llm = LLMClient()
