"""The three AI services, played by strict stand-ins: they answer in the real wire format and refuse
what the real ones refuse, so a request that passes here is one they accept."""
import asyncio
import hashlib
import json
import re
import types

import httpx
import pytest

from app import db
from app.ai import agent, engine, extract, providers
from app.ai.providers import AIError, AnthropicProvider, GeminiProvider, OpenAIProvider, OpenAIResponsesProvider
from app.config import settings


def brain(last: dict) -> tuple[str, list[tuple[str, dict]]]:
    """What the "model" says next, given the last thing it was told: (text, tool calls)."""
    if last["role"] == "user":
        if "JSON object" in last["system"]:
            books = re.findall(r"(?m)^#+ (The .+)$", last["content"])
            return json.dumps({"columns": ["title"], "rows": [{"title": b} for b in books]}), []
        url = re.search(r"https?://\S+", last["content"]) if "extraction assistant" in last["system"] else None
        if not url:
            return "# Title\n\nA short answer that cites its source [S1].", []
        return "Let me look.", [("scrape_website", {"urls": [url.group(0)]}), ("get_page_content", {"project_id": "nope"})]
    result = json.loads(last["content"][-1])
    if "Scrape first" in str(result.get("error")):            # the second of two parallel calls: look at the first
        result = json.loads(last["content"][0])
        return "", [("extract_data", {"project_id": result["project_id"], "instruction": "every title", "columns": ["title"]})]
    if "row_count" in result:
        return f"Found {result['row_count']} titles.", []
    return f"Unexpected: {result}", []


class Service:
    """Base of the stand-ins. `replies` can hold canned (status, body, headers) to send first."""

    def __init__(self):
        self.requests: list[dict] = []
        self.replies: list[tuple] = []
        self.refused: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append({"url": str(request.url), "headers": dict(request.headers), "body": body})
        if self.replies:
            status, reply, headers = (*self.replies.pop(0), {})[:3]
            return httpx.Response(status, content=reply if isinstance(reply, bytes) else json.dumps(reply), headers=headers)
        try:
            return httpx.Response(200, json=self.answer(request, body))
        except AssertionError as e:
            self.refused.append(str(e))
            return httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": str(e)}})


def sign(*parts) -> str:  # noqa: ANN002
    return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:24]


class Anthropic(Service):
    KEYS = {"model", "max_tokens", "system", "messages", "tools", "tool_choice", "output_config", "stop_sequences", "metadata"}

    def answer(self, request, body):
        assert request.headers["x-api-key"] and request.headers["anthropic-version"], "missing headers"
        for k in body:
            assert k in self.KEYS, f"{k}: not supported by this model"
        msgs = body["messages"]
        assert msgs and msgs[0]["role"] == "user", "messages: first message must use the user role"
        for i, m in enumerate(msgs):
            blocks = m["content"] if isinstance(m["content"], list) else [{"type": "text", "text": m["content"]}]
            assert blocks, f"messages.{i}: content must not be empty"
            for b in blocks:
                assert b["type"] != "text" or b["text"].strip(), "text content blocks must contain non-whitespace text"
            uses = [b["id"] for b in blocks if b["type"] == "tool_use"]
            if uses:
                after = msgs[i + 1]["content"] if i + 1 < len(msgs) else []
                got = [b["tool_use_id"] for b in after if isinstance(b, dict) and b["type"] == "tool_result"]
                assert got == uses, f"messages.{i}: `tool_use` ids were found without `tool_result` blocks immediately after"
                if not any(isinstance(m["content"], str) for m in msgs[i + 1:] if m["role"] == "user"):      # the current turn
                    assert blocks[0]["type"] == "thinking", f"messages.{i}: thinking blocks must be passed back"
                    assert blocks[0]["signature"] == sign(body["system"], msgs[:i]), "thinking blocks cannot be modified"
        last = msgs[-1]
        assert last["role"] == "user", "This model does not support assistant message prefill"
        told = [b["content"] for b in last["content"]] if isinstance(last["content"], list) else last["content"]
        text, calls = brain({"role": "tool" if isinstance(told, list) else "user", "content": told, "system": body["system"]})
        if calls:
            assert body.get("tools"), "no tools"
        content = [{"type": "thinking", "thinking": "", "signature": sign(body["system"], msgs)}]
        content += [{"type": "text", "text": text}] if text else []
        content += [{"type": "tool_use", "id": f"toolu_{len(msgs)}_{i}", "name": n, "input": a} for i, (n, a) in enumerate(calls)]
        return {"id": "msg_1", "type": "message", "role": "assistant", "content": content,
                "stop_reason": "tool_use" if calls else "end_turn", "usage": {"input_tokens": 1, "output_tokens": 1}}


class Responses(Service):
    KEYS = {"model", "instructions", "input", "max_output_tokens", "tools", "tool_choice", "store", "include", "reasoning", "text"}

    def answer(self, request, body):
        assert request.url.path == "/v1/responses" and request.headers["authorization"] == "Bearer test-key", "wrong address or key"
        for k in body:
            assert k in self.KEYS, f"Unsupported parameter: '{k}'"
        assert body.get("store") is False, "nothing may be stored"
        items, open_calls = body["input"], set()
        for i, it in enumerate(items):
            kind = it.get("type", "message")
            if kind == "reasoning":
                assert it.get("encrypted_content") == sign(items[:i]), f"Item with id '{it['id']}' not found"
                assert i + 1 < len(items) and items[i + 1].get("type") in ("function_call", "message"), "reasoning without its following item"
            elif kind == "function_call":
                assert isinstance(it["arguments"], str), "arguments must be a string"
                assert not it.get("id") or any(x.get("type") == "reasoning" for x in items[:i]), "function_call without its reasoning item"
                open_calls.add(it["call_id"])
            elif kind == "function_call_output":
                assert it["call_id"] in open_calls, "No tool call found for function call output"
                assert isinstance(it["output"], str), "output must be a string"
                open_calls.discard(it["call_id"])
            else:
                assert it["role"] in ("user", "assistant") and it["content"], "invalid message"
        assert not open_calls, f"No tool output found for function call {sorted(open_calls)}"
        for t in body.get("tools", []):
            assert t["type"] == "function" and t["name"] and t["parameters"]["type"] == "object" and t["strict"] is False, "bad tool"
        outputs = []
        for it in reversed(items):
            if it.get("type") != "function_call_output":
                break
            outputs.insert(0, it["output"])
        text, calls = brain({"role": "tool" if outputs else "user", "content": outputs or items[-1].get("content"), "system": body["instructions"]})
        reasoning = {"type": "reasoning", "id": f"rs_{len(items)}", "summary": []}
        if "reasoning.encrypted_content" in body.get("include", []):
            reasoning["encrypted_content"] = sign(items)
        out = [reasoning]
        out += [{"type": "message", "id": f"msg_{len(items)}", "role": "assistant", "status": "completed",
                 "content": [{"type": "output_text", "text": text, "annotations": []}]}] if text else []
        out += [{"type": "function_call", "id": f"fc_{len(items)}_{i}", "call_id": f"call_{len(items)}_{i}", "name": n,
                 "arguments": json.dumps(a), "status": "completed"} for i, (n, a) in enumerate(calls)]
        return {"id": "resp_1", "object": "response", "status": "completed", "incomplete_details": None, "output": out}


class ChatCompletions(Service):
    """Gemini's OpenAI-compatible endpoint; with signatures=False any other compatible server."""

    def __init__(self, signatures=True):
        super().__init__()
        self.signatures = signatures

    def answer(self, request, body):
        assert request.url.path.endswith("/chat/completions"), "wrong address"
        msgs, open_calls = body["messages"], set()
        for i, m in enumerate(msgs):
            if m["role"] == "tool":
                assert m["tool_call_id"] in open_calls and isinstance(m["content"], str), "tool message without its call"
                open_calls.discard(m["tool_call_id"])
                continue
            assert not open_calls, "An assistant message with 'tool_calls' must be followed by tool messages"
            assert m.get("content") or m.get("tool_calls"), f"messages.{i}: content is required"
            for n, c in enumerate(m.get("tool_calls") or []):
                json.loads(c["function"]["arguments"])
                open_calls.add(c["id"])
                if self.signatures and n == 0 and not any(x["role"] == "user" for x in msgs[i:]):
                    assert c.get("extra_content", {}).get("google", {}).get("thought_signature") == sign(i), "missing thought_signature"
        assert not open_calls, "tool calls without results"
        outputs = []
        for m in reversed(msgs):
            if m["role"] != "tool":
                break
            outputs.insert(0, m["content"])
        text, calls = brain({"role": "tool" if outputs else "user", "content": outputs or msgs[-1]["content"], "system": msgs[0]["content"]})
        message = {"role": "assistant", "content": text or None}
        if calls:
            message["tool_calls"] = [{"id": f"call_{len(msgs)}_{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)},
                                      **({"extra_content": {"google": {"thought_signature": sign(len(msgs))}}} if i == 0 and self.signatures else {})}
                                     for i, (n, a) in enumerate(calls)]
        return {"choices": [{"index": 0, "message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


@pytest.fixture()
def use(monkeypatch):
    """use(provider, service): every AI call goes to the stand-in, over real HTTP messages."""
    naps: list[float] = []

    def install(provider, service):
        # only for the AI calls: the scraper keeps the real client
        monkeypatch.setattr(providers, "httpx", types.SimpleNamespace(**{
            **vars(httpx), "AsyncClient": lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(service), **kw)}))
        providers.set_provider(provider)
        return service

    async def nap(seconds):
        naps.append(seconds)
    monkeypatch.setattr(providers.LLMProvider, "_unsupported", set())
    for key in ("anthropic_api_key", "openai_api_key", "gemini_api_key"):
        monkeypatch.setattr(settings, key, "test-key")
    install.naps, install.skip_waiting = naps, lambda: monkeypatch.setattr(
        providers, "asyncio", types.SimpleNamespace(**{**vars(asyncio), "sleep": nap}))
    yield install
    providers.set_provider(None)


SERVICES = {
    "anthropic": lambda: (AnthropicProvider("claude-sonnet-5-6", "claude-haiku-5-5"), Anthropic()),
    "openai": lambda: (OpenAIResponsesProvider("gpt-6.2-sol", "gpt-6.1-terra", "https://api.openai.com/v1"), Responses()),
    "gemini": lambda: (GeminiProvider("gemini-3.8-flash", "gemini-3.5-flash-lite"), ChatCompletions()),
    "compatible": lambda: (OpenAIProvider("local", "local", "http://llm.example/v1", "k"), ChatCompletions(signatures=False)),
}


@pytest.fixture(params=SERVICES)
def service(request, use):
    return use(*SERVICES[request.param]())


def chat(*messages) -> str:  # noqa: ANN002
    db.ensure_db()
    with db.session() as s:
        c = db.ChatSession(user_id=db.local_user_id(), title="t", messages=list(messages), status="running")
        s.add(c)
        s.flush()
        return c.id


def transcript(cid) -> list[dict]:
    with db.session() as s:
        return s.get(db.ChatSession, cid).messages


# ------------------------------------------------------------------ the whole assistant
def test_assistant_works_with_every_service(service, demo_url):
    """Two tools at once, then a third, then an answer; and a second message in the same chat."""
    cid = chat({"role": "user", "content": f"{demo_url}/catalogue/page-1.html every title"})
    asyncio.run(agent.Agent(cid).run())
    msgs = transcript(cid)
    assert not service.refused and msgs[-1]["content"] == "Found 8 titles."
    assert [m["name"] for m in msgs if m["role"] == "tool"] == ["scrape_website", "get_page_content", "extract_data"]
    assert not any("raw" in m for m in msgs)                       # the model's private notes aren't kept

    with db.session() as s:
        c = s.get(db.ChatSession, cid)
        c.messages, c.status = [*c.messages, {"role": "user", "content": f"again {demo_url}/catalogue/page-2.html"}], "running"
    asyncio.run(agent.Agent(cid).run())
    assert not service.refused and transcript(cid)[-1]["content"] == "Found 8 titles."


def test_assistant_recovers_from_an_interrupted_or_stopped_turn(service, demo_url):
    cid = chat({"role": "user", "content": f"{demo_url}/index.html titles"},
               {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "scrape_website", "input": {}}]},
               {"role": "assistant", "content": "", "tool_calls": [], "error": "Interrupted"},
               {"role": "user", "content": "hello?"},
               {"role": "assistant", "content": "Stopped.", "tool_calls": []},
               {"role": "assistant", "content": " \n", "tool_calls": []},
               {"role": "user", "content": "and now?"})
    asyncio.run(agent.Agent(cid).run())
    assert not service.refused and "cites its source" in transcript(cid)[-1]["content"]


def test_documents_and_extraction_with_every_service(service, demo_url):
    from tests.test_extraction import doc_for
    page = doc_for(demo_url, "catalogue/page-1.html")
    assert "cites its source" in asyncio.run(engine.generate("faq", [page], {})).markdown
    assert len(asyncio.run(extract.extract_table([page], "every title", ["title"]))["rows"]) == 8
    long = {**page, "content": page["content"] * 200}              # read in chunks, by the fast model
    assert asyncio.run(engine.generate("faq", [long], {})).stats["strategy"] == "map-reduce"
    assert not service.refused and len({r["body"]["model"] for r in service.requests}) == (1 if "llm.example" in service.requests[0]["url"] else 2)


# ------------------------------------------------------------------------- bad days
def ask(provider, **kw):
    return asyncio.run(provider.complete("s", "hello", **kw))


def test_setting_a_model_does_not_know_is_dropped_once(use):
    p, s = SERVICES["anthropic"]()
    use(p, s).replies = [(400, {"type": "error", "error": {"message": "output_config.effort: This model does not support effort"}})]
    assert ask(p, fast=True) and ["output_config" in r["body"] for r in s.requests] == [True, False]
    assert ask(p, fast=True) and "output_config" not in s.requests[-1]["body"]           # remembered

    p, s = SERVICES["openai"]()
    use(p, s).replies = [(400, {"error": {"message": "Encrypted content is not supported with this model."}})]
    tools = [{"name": "scrape_website", "description": "d", "parameters": {"type": "object", "properties": {}}}]
    turn = asyncio.run(p.chat(agent.SYSTEM, [{"role": "user", "content": "https://a.example/ x"}], tools))
    history = [{"role": "user", "content": "https://a.example/ x"},
               {"role": "assistant", "content": turn.text, "raw": turn.raw, "tool_calls": [{"id": c.id, "name": c.name, "input": c.input} for c in turn.tool_calls]},
               *({"role": "tool", "tool_call_id": c.id, "name": c.name, "content": '{"row_count": 3}'} for c in turn.tool_calls)]
    assert asyncio.run(p.chat(agent.SYSTEM, history, tools)).text == "Found 3 titles." and not s.refused


@pytest.mark.parametrize("name,replies,kind", [
    ("anthropic", [(401, {"error": {"message": "invalid x-api-key"}})], "auth"),
    ("anthropic", [(400, {"error": {"message": "Your credit balance is too low"}})], "quota"),
    ("anthropic", [(400, {"error": {"message": "prompt is too long: 250000 tokens > 200000 maximum"}})], "context"),
    ("anthropic", [(200, {"content": [], "stop_reason": "refusal"})], "refusal"),
    ("anthropic", [(404, {"error": {"message": "model: claude-9"}})], "api"),
    ("openai", [(429, {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}})], "quota"),
    ("openai", [(200, {"status": "failed", "error": {"message": "server_error"}, "output": []})], "api"),
    ("openai", [(200, {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "no"}]}]})], "refusal"),
    ("gemini", [(429, [{"error": {"message": "Quota exceeded for metric: GenerateRequestsPerDayPerProject"}}])], "quota"),
    ("gemini", [(400, [{"error": {"message": "API key not valid. Please pass a valid API key."}}])], "auth"),
    ("gemini", [(200, {"choices": []})], "bad_output"),
    ("compatible", [(200, b"<html>gateway</html>")] * 4, "api"),
    ("compatible", [(503, b"")] * 4, "overloaded"),
])
def test_errors_say_what_is_wrong(use, name, replies, kind):
    p, s = SERVICES[name]()
    use(p, s).replies = replies
    use.skip_waiting()
    with pytest.raises(AIError) as e:
        ask(p)
    assert e.value.kind == kind, str(e.value)


def test_long_answers_get_more_time_and_long_waits_are_not_repeated(use, monkeypatch):
    waits = []

    def never(request):
        waits.append(request.extensions["timeout"]["read"])
        raise httpx.ReadTimeout("still thinking", request=request)
    p, _ = SERVICES["openai"]()
    use(p, never)
    use.skip_waiting()
    monkeypatch.setattr(settings, "ai_timeout", 100)
    for size in (1000, 16000):
        with pytest.raises(AIError) as e:
            ask(p, max_tokens=size)
        assert e.value.kind == "timeout"
    assert len(waits) == 2 and waits[0] >= 100 and waits[1] == (16000 + providers.THINKING_ROOM) / 60
    monkeypatch.setattr(settings, "serverless", True)
    with pytest.raises(AIError):
        ask(p, max_tokens=16000)
    assert waits[-1] == 270


def test_waits_as_long_as_the_service_asks(use):
    p, s = SERVICES["gemini"]()
    use(p, s).replies = [(429, [{"error": {"message": "Quota exceeded for requests per minute, check your billing. Please retry in 21.5s."}}]),
                         (503, b""), (429, {"error": {"message": "slow down"}}, {"Retry-After": "7"})]
    use.skip_waiting()
    assert "cites" in ask(p) and use.naps[0] >= 21.5 and use.naps[2] >= 7 and len(s.requests) == 4


def test_answer_cut_off_by_the_limit(use):
    p, s = SERVICES["anthropic"]()
    cut = (200, {"content": [{"type": "text", "text": "It stops in the mid"}], "stop_reason": "max_tokens"})
    use(p, s).replies = [cut]
    out = ask(p, max_tokens=1000)
    assert "cites its source" in out and s.requests[1]["body"]["max_tokens"] > 2 * s.requests[0]["body"]["max_tokens"] - 1
    s.replies = [cut, cut]
    assert ask(p).truncated                                        # kept, and marked as incomplete
    s.replies = [(200, {"content": [{"type": "thinking", "thinking": ""}], "stop_reason": "max_tokens"})] * 2
    with pytest.raises(AIError):
        ask(p)


# --------------------------------------------------------------------------- settings
def test_provider_follows_the_key_and_old_models_are_replaced(monkeypatch):
    from app import config
    for k in ("AI_PROVIDER", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
        monkeypatch.setenv(k, "")
    assert config._ai_provider() == "anthropic"
    monkeypatch.setenv("GEMINI_API_KEY", " 'abc' ")
    assert config._ai_provider() == "gemini" and config._key("GEMINI_API_KEY") == "abc"
    monkeypatch.setenv("AI_PROVIDER", "Claude")
    assert config._ai_provider() == "anthropic"
    monkeypatch.setattr(config, "_MODEL_NOTES", [])
    monkeypatch.setenv("OPENAI_MODEL", "gpt-5")
    assert config._model("OPENAI_MODEL", "x") == "gpt-6.2-sol" and "gpt-5" in config._MODEL_NOTES[0]
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    assert config._model("OPENAI_MODEL", "x") == "gpt-6-luna"


def test_key_in_the_wrong_setting_is_explained_and_never_sent(monkeypatch):
    for name, value in (("ai_provider", "gemini"), ("anthropic_api_key", None), ("gemini_api_key", None), ("openai_api_key", "sk-ant-api03-xyz"),
                        ("openai_base_url", "https://api.openai.com/v1")):
        monkeypatch.setattr(settings, name, value)
    note = settings.ai_notes()[-1]
    assert "Move it to ANTHROPIC_API_KEY, set AI_PROVIDER=anthropic" in note and "xyz" not in note
    monkeypatch.setattr(settings, "ai_provider", "openai")
    with pytest.raises(AIError):                                   # it would go to the wrong company
        providers.get_provider()
    monkeypatch.setattr(settings, "openai_base_url", "https://gateway.example/v1")
    assert settings.ai_configured()                                # compatible services have keys of any kind
    monkeypatch.setattr(settings, "openai_base_url", "https://api.openai.com/v1")
    monkeypatch.setattr(settings, "openai_api_key", None)
    monkeypatch.setattr(settings, "gemini_api_key", "AIzaXYZ")
    assert "Set AI_PROVIDER=gemini" in settings.ai_notes()[-1]


def test_openai_itself_and_compatible_servers_use_different_apis(monkeypatch):
    monkeypatch.setattr(settings, "ai_provider", "openai")
    monkeypatch.setattr(settings, "openai_api_key", "k")
    monkeypatch.setattr(settings, "openai_base_url", "https://api.openai.com/v1")
    assert type(providers.get_provider()) is OpenAIResponsesProvider
    monkeypatch.setattr(settings, "openai_base_url", "http://localhost:11434/v1")
    assert type(providers.get_provider()) is OpenAIProvider
