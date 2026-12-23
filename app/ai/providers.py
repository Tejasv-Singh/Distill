"""Swappable LLM providers. Add a provider by subclassing LLMProvider and registering it."""
from __future__ import annotations

import asyncio
import json
import random
import re
from dataclasses import dataclass, field

import httpx

from ..config import settings


class AIError(Exception):
    MESSAGES = {
        "not_configured": "AI isn't configured. Add ANTHROPIC_API_KEY, OPENAI_API_KEY or GEMINI_API_KEY (with AI_PROVIDER) to .env and restart.",
        "auth": "The AI provider rejected the API key.",
        "rate_limit": "The AI provider is rate-limiting requests. Try again in a minute.",
        "quota": "The AI provider says this key has no credit or quota left.",
        "context": "The content is too long for the model, even after chunking.",
        "timeout": "The AI provider took too long to respond. Try again, or choose fewer pages or less detail.",
        "overloaded": "The AI provider is overloaded. Try again shortly.",
        "refusal": "The AI model declined to write about this content.",
        "api": "The AI provider returned an error.",
        "bad_output": "The AI returned output that couldn't be used.",
    }

    def __init__(self, kind: str, detail: str = ""):
        self.kind = kind
        super().__init__(f"{self.MESSAGES.get(kind, 'AI error.')} {detail}".strip())


class Completion(str):
    """The model's text. `truncated` is True when it stopped at the token limit, not at the end."""
    truncated: bool = False

    def __new__(cls, text: str = "", truncated: bool = False):  # noqa: ANN204
        c = super().__new__(cls, text)
        c.truncated = truncated
        return c


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict
    # provider data that must be sent back unchanged on the next turn
    # (e.g. Gemini's extra_content.google.thought_signature)
    extra: dict | None = None


@dataclass
class AssistantTurn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    # The provider's own version of this turn, {"provider", "items"}. Reasoning models want
    # their thinking blocks back, unchanged, together with the tool results.
    raw: dict | None = None


# Provider-neutral chat messages used by the agent:
#   {"role": "user", "content": str}
#   {"role": "assistant", "content": str, "tool_calls": [{"id", "name", "input"}], "raw": {...} | absent}
#   {"role": "tool", "tool_call_id": str, "name": str, "content": str}
# Tools: [{"name", "description", "parameters": <JSON schema>}]

# Reasoning models count their thinking towards the output limit, so every limit gets this much
# room on top of what the answer needs. Unused tokens cost nothing.
THINKING_ROOM = 8000


class LLMProvider:
    name = "base"

    def __init__(self, model: str, fast_model: str):
        self.model, self.fast_model = model, fast_model

    async def complete(self, system: str, user: str, *, fast: bool = False, max_tokens: int = 4000) -> str:
        """One answer. `fast` is for mechanical steps (notes, extraction): cheaper model, less
        thinking. If the model used up the limit without finishing, it is asked once more with a
        larger one; what is still cut short after that comes back as a truncated Completion."""
        room = max_tokens + THINKING_ROOM
        out = await self._complete(system, user, fast, room)
        if out.truncated:
            longer = await self._complete(system, user, fast, room * 2 + 8000)
            out = longer if len(longer) >= len(out) else out
        if out.truncated and not out.strip():
            raise AIError("bad_output", "(it used its whole token limit without writing an answer)")
        return out

    async def _complete(self, system: str, user: str, fast: bool, max_tokens: int) -> Completion:
        raise NotImplementedError

    async def chat(self, system: str, messages: list[dict], tools: list[dict], *,
                   max_tokens: int = 4000) -> AssistantTurn:
        """One assistant turn with tool calling."""
        raise NotImplementedError

    @classmethod
    def _raw_items(cls, message: dict) -> list | None:
        raw = message.get("raw") or {}
        return raw.get("items") if raw.get("provider") == cls.name else None

    # (model, setting) pairs a provider turned down, so each is only tried once per process
    _unsupported: set[tuple[str, str]] = set()

    async def _post_with(self, url: str, headers: dict, payload: dict, optional: dict) -> dict:
        """_post with settings that not every model knows, such as the thinking effort. If the
        provider rejects one, the request is repeated without it."""
        extra = {k: v for k, v in optional.items() if (payload["model"], k) not in self._unsupported}
        while True:
            try:
                return await self._post(url, headers, {**payload, **extra})
            except AIError as e:
                words = {"output_config": "effort", "reasoning": "reasoning", "reasoning_effort": "reasoning", "include": "encrypted"}
                bad = next((k for k in extra if e.kind == "api" and re.search(rf"{k}|{words.get(k, k)}", str(e), re.I)), None)
                if bad is None:
                    raise
                self._unsupported.add((payload["model"], bad))
                del extra[bad]

    async def _post(self, url: str, headers: dict, payload: dict) -> dict:
        """POST with retries on transient errors."""
        # Models that think first can need minutes, so a request that allows a long answer gets more time
        # than AI_TIMEOUT, but less than a serverless function has.
        tokens = max(payload.get(k) or 0 for k in ("max_tokens", "max_output_tokens", "max_completion_tokens"))
        patience = max(settings.ai_timeout, tokens / 60)
        patience = min(patience, 270) if settings.serverless else patience
        last: AIError | None = None
        attempts = 4
        for attempt in range(attempts):
            wait = (2 ** attempt) + random.random()
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(patience, connect=15)) as c:
                    r = await c.post(url, headers=headers, json=payload)
            except httpx.TimeoutException:
                last = AIError("timeout")
                if attempt >= 1 or patience > 60:      # another long wait rarely ends differently
                    break
            except httpx.HTTPError as e:
                last = AIError("api", type(e).__name__)
            else:
                if r.status_code == 200:
                    try:
                        data = r.json()
                    except ValueError:
                        data = None
                    if isinstance(data, dict):
                        return data
                    last = AIError("api", "(its reply wasn't JSON; check the provider's base URL)")
                else:
                    last = self._http_error(r)
                    if last.kind not in ("rate_limit", "overloaded"):
                        raise last
                    after = _retry_after(r)
                    if after is not None:
                        if after > 45:
                            raise last
                        wait = max(wait, after)
            if attempt < attempts - 1:
                await asyncio.sleep(wait)
        raise last or AIError("api")

    @staticmethod
    def _http_error(r: httpx.Response) -> AIError:
        body = r.text[:2000]
        low = body.lower()
        detail = _short_error(body)
        if r.status_code in (401, 403) or "api key not valid" in low or "api_key_invalid" in low:      # Gemini: HTTP 400
            return AIError("auth", f"({detail})" if detail else "")
        if r.status_code == 429:
            # Gemini words its per-minute limit like an empty account, but says when to try again
            if "insufficient_quota" in low or "perday" in low or ("billing" in low and _retry_after(r) is None):
                return AIError("quota", f"({detail})")
            return AIError("rate_limit")
        if r.status_code in (500, 502, 503, 504, 529):
            return AIError("overloaded")
        if r.status_code in (400, 413) and any(w in low for w in (
                "prompt is too long", "context length", "context_length", "context window", "maximum context", "too many tokens",
                "exceeds the maximum number of tokens", "request too large", "input token count")):
            return AIError("context")
        if "credit balance" in low:
            return AIError("quota", f"({detail})")
        return AIError("api", f"(HTTP {r.status_code}: {detail})")


def _retry_after(r: httpx.Response) -> float | None:
    """Seconds to wait according to the provider (header, or Gemini's text), if it says."""
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", r.headers.get("retry-after", "")) \
        or re.search(r'"retryDelay":\s*"(\d+(?:\.\d+)?)s"|retry in (\d+(?:\.\d+)?)\s*s', r.text[:4000], re.I)
    return float(next(g for g in m.groups() if g)) if m else None


def _short_error(body: str) -> str:
    try:
        j = json.loads(body)
        j = j[0] if isinstance(j, list) and j else j          # Gemini wraps errors in a list
        err = j.get("error", j)
        return str(err.get("message", err) if isinstance(err, dict) else err)[:200]
    except (ValueError, AttributeError):
        return body[:200]


def _arguments(raw) -> dict:  # noqa: ANN001
    """Tool arguments from the model's JSON. Broken JSON becomes {}; the tool then reports what is missing."""
    try:
        args = json.loads(raw or "{}") if isinstance(raw, str) else raw
    except ValueError:
        args = {}
    return args if isinstance(args, dict) else {}


class AnthropicProvider(LLMProvider):
    """Claude, through the Messages API. The current models think before answering, don't accept
    sampling settings such as temperature, and need their thinking blocks back during tool use:
    https://platform.claude.com/docs/en/models/sonnet-5-6/migration-guide"""
    name = "anthropic"

    async def _call(self, payload: dict, optional: dict | None = None) -> dict:
        data = await self._post_with(
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": settings.anthropic_api_key or "", "anthropic-version": "2023-06-01",
             "content-type": "application/json"}, payload, optional or {})
        if data.get("stop_reason") == "refusal":
            raise AIError("refusal")
        if data.get("stop_reason") == "model_context_window_exceeded" and not data.get("content"):
            raise AIError("context")
        return data

    async def _complete(self, system, user, fast, max_tokens):  # noqa: ANN001, ANN202
        data = await self._call({"model": self.fast_model if fast else self.model, "max_tokens": max_tokens,
                                 "system": system, "messages": [{"role": "user", "content": user}]},
                                {"output_config": {"effort": "low"}} if fast else {})
        text = "".join(b.get("text", "") for b in data.get("content") or [] if b.get("type") == "text")
        return Completion(text, data.get("stop_reason") in ("max_tokens", "model_context_window_exceeded"))

    @classmethod
    def to_messages(cls, messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                blocks = cls._raw_items(m)
                if blocks is None:
                    blocks = [{"type": "text", "text": m["content"]}] if (m.get("content") or "").strip() else []
                    blocks += [{"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["input"]}
                               for c in m.get("tool_calls", [])]
                out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "…"}]})
            elif m["role"] == "tool":
                block = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
                # consecutive tool results belong in one user message
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                        and out[-1]["content"] and out[-1]["content"][0].get("type") == "tool_result":
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
        return out

    async def chat(self, system, messages, tools, *, max_tokens=4000):  # noqa: ANN001
        data = await self._call(
            {"model": self.model, "max_tokens": max_tokens + THINKING_ROOM, "system": system,
             "messages": self.to_messages(messages),
             "tools": [{"name": t["name"], "description": t["description"], "input_schema": t["parameters"]}
                       for t in tools]})
        content = data.get("content") or []
        turn = AssistantTurn(raw={"provider": self.name, "items": content} if content else None)
        for b in content:
            if b.get("type") == "text":
                turn.text += b.get("text", "")
            elif b.get("type") == "tool_use":
                turn.tool_calls.append(ToolCall(b["id"], b["name"], _arguments(b.get("input"))))
        return turn


class OpenAIProvider(LLMProvider):
    """Any endpoint that speaks OpenAI's Chat Completions: Gemini, OpenRouter, Ollama, LM Studio...
    OpenAI's own models are served by OpenAIResponsesProvider."""
    name = "openai"
    token_param = "max_completion_tokens"
    fast_options: dict = {}            # unknown servers get no extras

    def __init__(self, model: str, fast_model: str, base_url: str | None = None, api_key: str | None = None):
        super().__init__(model, fast_model)
        self.base_url = (base_url or settings.openai_base_url).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.openai_api_key

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}

    async def _complete(self, system, user, fast, max_tokens):  # noqa: ANN001, ANN202
        data = await self._post_with(
            self.base_url + "/chat/completions", self._headers(),
            {"model": self.fast_model if fast else self.model, self.token_param: max_tokens,
             "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]},
            self.fast_options if fast else {})
        try:
            choice = data["choices"][0]
            return Completion(choice["message"].get("content") or "", choice.get("finish_reason") == "length")
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise AIError("bad_output") from e

    @staticmethod
    def to_messages(system: str, messages: list[dict]) -> list[dict]:
        out: list[dict] = [{"role": "system", "content": system}]
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                msg: dict = {"role": "assistant", "content": m.get("content") or None}
                if m.get("tool_calls"):
                    calls = []
                    for c in m["tool_calls"]:
                        call = {"id": c["id"], "type": "function",
                                "function": {"name": c["name"], "arguments": json.dumps(c["input"])}}
                        if c.get("extra"):
                            call.update(c["extra"])      # e.g. {"extra_content": {"google": {...}}}
                        calls.append(call)
                    msg["tool_calls"] = calls
                elif not msg["content"]:
                    msg["content"] = "…"                 # neither text nor calls: not a valid message
                out.append(msg)
            elif m["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": m["tool_call_id"], "content": m["content"]})
        return out

    async def chat(self, system, messages, tools, *, max_tokens=4000):  # noqa: ANN001
        data = await self._post(
            self.base_url + "/chat/completions", self._headers(),
            {"model": self.model, self.token_param: max_tokens + THINKING_ROOM,
             "messages": self.to_messages(system, messages),
             "tools": [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                         "parameters": t["parameters"]}} for t in tools]},
        )
        try:
            msg = data["choices"][0]["message"]
            turn = AssistantTurn(text=msg.get("content") or "")
            for c in msg.get("tool_calls") or []:
                extra = {"extra_content": c["extra_content"]} if c.get("extra_content") else None
                turn.tool_calls.append(ToolCall(c.get("id") or f"call_{len(messages)}_{len(turn.tool_calls)}", c["function"]["name"],
                                                _arguments(c["function"].get("arguments")), extra))
        except (KeyError, IndexError, TypeError, AttributeError) as e:
            raise AIError("bad_output") from e
        return turn


class OpenAIResponsesProvider(OpenAIProvider):
    """OpenAI's own API. Its current models only support tools through the Responses API:
    https://developers.openai.com/api/docs/guides/function-calling
    Nothing is stored at OpenAI (store: false), so the reasoning items come back encrypted and are
    sent along with the tool results."""

    async def _respond(self, payload: dict, optional: dict | None = None) -> tuple[list[dict], bool]:
        data = await self._post_with(self.base_url + "/responses", self._headers(), {"store": False, **payload}, optional or {})
        if data.get("status") == "failed":
            raise AIError("api", f"({(data.get('error') or {}).get('message', 'the request failed')})")
        items = [i for i in data.get("output") or [] if isinstance(i, dict)]
        return items, (data.get("incomplete_details") or {}).get("reason") == "max_output_tokens"

    @staticmethod
    def _text(items: list[dict]) -> str:
        parts = [c for i in items if i.get("type") == "message" for c in i.get("content") or []]
        text = "".join(c.get("text", "") for c in parts if c.get("type") == "output_text")
        if not text and any(c.get("type") == "refusal" for c in parts):
            raise AIError("refusal")
        return text

    async def _complete(self, system, user, fast, max_tokens):  # noqa: ANN001, ANN202
        items, truncated = await self._respond({"model": self.fast_model if fast else self.model, "instructions": system,
                                                "input": [{"role": "user", "content": user}], "max_output_tokens": max_tokens},
                                               {"reasoning": {"effort": "low"}} if fast else {})
        return Completion(self._text(items), truncated)

    @classmethod
    def to_input(cls, messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for m in messages:
            if m["role"] == "user":
                out.append({"role": "user", "content": m["content"]})
            elif m["role"] == "assistant":
                raw = cls._raw_items(m)
                # reasoning can only be sent back encrypted: OpenAI keeps no copy to look it up in
                if raw is not None and all(i.get("encrypted_content") for i in raw if i.get("type") == "reasoning"):
                    out += raw
                    continue
                if m.get("content"):
                    out.append({"role": "assistant", "content": m["content"]})
                out += [{"type": "function_call", "call_id": c["id"], "name": c["name"], "arguments": json.dumps(c["input"])}
                        for c in m.get("tool_calls") or []]
            elif m["role"] == "tool":
                out.append({"type": "function_call_output", "call_id": m["tool_call_id"], "output": m["content"]})
        return out

    async def chat(self, system, messages, tools, *, max_tokens=4000):  # noqa: ANN001
        items, _ = await self._respond({
            "model": self.model, "instructions": system, "input": self.to_input(messages),
            "max_output_tokens": max_tokens + THINKING_ROOM,
            # strict mode would make every optional argument required
            "tools": [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["parameters"],
                       "strict": False} for t in tools]}, {"include": ["reasoning.encrypted_content"]})
        turn = AssistantTurn(text=self._text(items), raw={"provider": self.name, "items": items} if items else None)
        turn.tool_calls = [ToolCall(i["call_id"], i["name"], _arguments(i.get("arguments")))
                           for i in items if i.get("type") == "function_call"]
        return turn


class GeminiProvider(OpenAIProvider):
    """Google Gemini (AI Studio key) through its OpenAI-compatible endpoint. Thought signatures on
    tool calls are preserved via ToolCall.extra, which Gemini 3 requires for multi-turn tool use."""
    name = "gemini"
    token_param = "max_tokens"
    fast_options = {"reasoning_effort": "low"}

    def __init__(self, model: str, fast_model: str):
        super().__init__(model, fast_model, settings.gemini_base_url, settings.gemini_api_key)


_override: LLMProvider | None = None


def set_provider(p: LLMProvider | None) -> None:
    """Used by tests (and could be used for per-user provider selection)."""
    global _override
    _override = p


def get_provider() -> LLMProvider:
    if _override:
        return _override
    if not settings.ai_configured():
        raise AIError("not_configured")
    if settings.ai_provider == "openai":
        cls = OpenAIResponsesProvider if "api.openai.com" in settings.openai_base_url else OpenAIProvider
        return cls(settings.openai_model, settings.openai_fast_model)
    if settings.ai_provider == "gemini":
        return GeminiProvider(settings.gemini_model, settings.gemini_fast_model)
    return AnthropicProvider(settings.anthropic_model, settings.anthropic_fast_model)


def ai_status() -> dict:
    if _override:
        return {"configured": True, "provider": _override.name, "model": _override.model}
    model = {"openai": settings.openai_model, "gemini": settings.gemini_model}.get(settings.ai_provider,
                                                                                   settings.anthropic_model)
    return {"configured": settings.ai_configured(), "provider": settings.ai_provider, "model": model}
