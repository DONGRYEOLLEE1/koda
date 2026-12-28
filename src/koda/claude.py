"""Claude, over Anthropic's own API: another shape of messages than the one all other providers share, and a cache the client has to ask for.

What a reply consists of comes back in the next request as it was, the empty thoughts too. The service signs each thought for the conversation in front of it and refuses one behind a changed past. koda's conversation only grows at its end, and where a cut changes it after all, the service is told to drop the thoughts that no longer fit.
"""
from __future__ import annotations

import asyncio
import json
import re
from importlib.util import find_spec
from typing import Any
from weakref import WeakKeyDictionary

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, SystemMessage, ToolMessage
from langchain_core.messages.utils import message_chunk_to_message
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import SecretStr

from .transcript import BROKEN_OFF

HOST = "api.anthropic.com"
INSTALL = ("Claude 를 쓰려면 anthropic 패키지가 필요합니다. koda 를 `claude` 와 함께 다시 설치하세요:\n"
           "  uv tool install --python 3.13 --force \"koda[tui,claude] @ git+https://github.com/DONGRYEOLLEE1/koda\"")
_BETAS = {"display": "thinking-display-updates-2026-08-18", "block_binding": "thinking-binding-controls-2026-08-01"}       # field of _THINKING -> the header it needs
_THINKING = {"type": "adaptive", "display": "updates", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}        # updates: what the model says between two calls comes as a thought with text in it. A real thought comes empty
_CACHED = {"type": "ephemeral"}
_ENDS = {"end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length", "model_context_window_exceeded": "length", "refusal": "content_filter"}
_EMPTY = "(출력 없음)"
_LATE = {"overloaded_error": 529, "rate_limit_error": 429, "timeout_error": 504, "invalid_request_error": 400}        # an error inside a stream comes with the 200 the stream began with
_LEAST = 8_192              # tokens for a short answer: a thought comes in front of it, even of a yes or no
_NOT_KNOWN = {"display": re.compile("display", re.I), "block_binding": re.compile("block_binding|prefix_mismatch", re.I), "thinking": re.compile("adaptive|thinking", re.I)}       # how a refusal names what a model of before does not take
_lacks: dict[str, set[str]] = {}        # model name -> what it has refused. It is left out of every request from then on
_NAME = re.compile(r"[^a-zA-Z0-9_-]")     # what the id of a call may not have here. Other servers write functions.read_file:0
_clients: WeakKeyDictionary = WeakKeyDictionary()       # event loop -> {(address, key): client}. A connection belongs to the loop it was opened in, and every turn has its own


def is_json(text: str) -> bool:
    try:
        json.loads(text or "{}", strict=False)      # the rule LangChain reads calls by: a raw line break inside a string is a slip, not a cut
        return True
    except ValueError:
        return False


def missing() -> str:
    """What to tell the user when the package for it is not there."""
    return "" if find_spec("anthropic") else INSTALL


def _picture(url: str) -> dict:
    if not url.startswith("data:"):
        return {"type": "image", "source": {"type": "url", "url": url}}
    kind, _, data = url[5:].partition(";base64,")
    return {"type": "image", "source": {"type": "base64", "media_type": kind, "data": data}}


def _blocks(content) -> list[dict]:
    """Text and pictures of a message in the user's place, or of a tool result."""
    out = []
    for b in [content] if isinstance(content, str) else content or []:
        if isinstance(b, dict) and b.get("type") == "image_url":
            url = b["image_url"]
            out.append(_picture(url["url"] if isinstance(url, dict) else url))
        elif (text := b if isinstance(b, str) else b.get("text") or "").strip():        # a blank one is refused, and it would stay in the conversation
            out.append({"type": "text", "text": text})
    return out


def _own(message: AIMessage, names: dict, thoughts: bool) -> list[dict]:
    """A reply of the model as it was: its thoughts, words and calls in their order. tool_calls says what the calls are, because koda may have put one right; the content only says where they stood."""
    calls = {c["id"]: {"type": "tool_use", "id": names[c["id"]], "name": c["name"], "input": c["args"]} for c in message.tool_calls}
    out = []
    for b in [{"type": "text", "text": message.content}] if isinstance(message.content, str) else message.content:
        kind = b.get("type") if isinstance(b, dict) else "text"
        if kind == "tool_use":
            if call := calls.pop(b.get("id"), None):
                out.append(call)
        elif kind in ("thinking", "redacted_thinking") and not thoughts:
            continue
        elif kind == "thinking" and b.get("signature"):
            out.append({"type": "thinking", "thinking": b.get("thinking") or "", "signature": b["signature"]})
        elif kind == "redacted_thinking":
            out.append({"type": kind, "data": b["data"]})
        elif kind == "text" and (text := b if isinstance(b, str) else b.get("text") or "").strip():       # what another provider has written has no more than its words here
            out.append({"type": "text", "text": text})
    return [*out, *calls.values()]


def to_claude(messages, thoughts: bool = True) -> tuple[list[dict], list[dict]]:
    """(system, messages). Results and what follows them stand in one message of the user. An id is used for one call alone, where some servers begin anew with every reply."""
    system, out, used, names = [], [], set(), {}
    for m in messages:
        if isinstance(m, SystemMessage):
            system += _blocks(m.content)
            continue
        if isinstance(m, AIMessage):
            names = {}
            for c in m.tool_calls:
                name = _NAME.sub("_", c["id"] or "call")
                while name in used:
                    name += "_"
                names[c["id"]] = name
                used.add(name)
            role, blocks = "assistant", _own(m, names, thoughts)
        elif isinstance(m, ToolMessage):
            role, blocks = "user", [{"type": "tool_result", "tool_use_id": names.get(m.tool_call_id, m.tool_call_id), "content": _blocks(m.content) or _EMPTY, "is_error": m.status == "error"}]
        else:
            role, blocks = "user", _blocks(m.content)
        if not blocks:
            continue
        if out and out[-1]["role"] == role == "user":
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": blocks})
    return system, out


def _usage(start, end) -> dict:
    """The prompt with what came out of the cache, as everybody else counts it."""
    read, written = start.cache_read_input_tokens or 0, start.cache_creation_input_tokens or 0
    prompt, reply, details = start.input_tokens + read + written, end.output_tokens, getattr(end, "output_tokens_details", None)
    return {"input_tokens": prompt, "output_tokens": reply, "total_tokens": prompt + reply, "input_token_details": {"cache_read": read, "cache_creation": written},
            "output_token_details": {"reasoning": details.thinking_tokens if details else 0}}


class ClaudeChat(BaseChatModel):
    """The fields have the names under which the rest of koda knows those of the other models."""

    model_name: str
    openai_api_base: str = "https://api.anthropic.com"
    openai_api_key: SecretStr = SecretStr("")
    max_tokens: int = 32_768
    reasoning_effort: str = "medium"
    temperature: float | None = None            # the current models take none
    max_retries: int = 2
    request_timeout: float = 600.0              # of silence. The service sends a sign of life while a model thinks
    use_responses_api: bool = False
    replay_reasoning: bool = False
    replay_empty_reasoning: bool = False

    @property
    def _llm_type(self) -> str:
        return "claude"

    @property
    def _identifying_params(self) -> dict[str, Any]:
        return {"model_name": self.model_name}

    def _client(self):
        try:
            from anthropic import AsyncAnthropic, Timeout
        except ImportError as e:
            raise RuntimeError(INSTALL) from e
        clients = _clients.setdefault(asyncio.get_running_loop(), {})
        base, key = self.openai_api_base.rstrip("/").removesuffix("/v1"), self.openai_api_key.get_secret_value()        # the package adds /v1 itself
        if (base, key) not in clients:
            clients[base, key] = AsyncAnthropic(api_key=key, base_url=base, timeout=Timeout(self.request_timeout, connect=30.0), open_telemetry=False)       # langfuse would count each call twice
        return clients[base, key].with_options(max_retries=self.max_retries)

    def _effort(self) -> str:
        from .llm import EFFORTS, effort_of
        wanted, instead = self.reasoning_effort, effort_of(self.model_name, self.reasoning_effort)
        if instead != wanted:       # the model has refused that one
            return instead
        return "low" if wanted in ("", "none", "minimal") else wanted if wanted in EFFORTS else "medium"        # it always thinks

    def with_effort(self, effort: str, **changes) -> "ClaudeChat":
        """The same model for other work. "": as little thinking as it can do with, because it cannot be told not to."""
        room = changes.get("max_tokens") or self.max_tokens
        return self.model_copy(update={**changes, "reasoning_effort": effort or "low", "max_tokens": room if effort else max(room, _LEAST)})

    def bind_tools(self, tools, *, tool_choice=None, **kw):
        ready = []
        for t in tools:
            f = convert_to_openai_tool(t)["function"]
            ready.append({"name": f["name"], "description": f.get("description") or "", "input_schema": f.get("parameters") or {"type": "object", "properties": {}}, "eager_input_streaming": True})
        return self.bind(tools=ready, **({"tool_choice": tool_choice} if tool_choice else {}))

    def with_structured_output(self, schema, *, method=None, **kw):
        """method: there is one way here, whatever is set for the main model beside it."""
        async def ask(messages, config=None):
            reply = await self.ainvoke(messages, config, answer_as=schema)
            return schema.model_validate_json(reply.text)
        return RunnableLambda(ask)

    def _request(self, messages, tools=None, tool_choice=None, answer_as=None, max_completion_tokens=None, **_) -> dict:
        lacks = _lacks.get(self.model_name, set())
        system, told = to_claude(messages, "thinking" not in lacks)
        config = {"effort": effort} if (effort := self._effort()) else {}
        request: dict = {"model": self.model_name, "max_tokens": max_completion_tokens or self.max_tokens, "messages": told}
        if "thinking" not in lacks:
            request["thinking"] = {k: v for k, v in _THINKING.items() if k not in lacks}
            request |= {"betas": betas} if (betas := [b for field, b in _BETAS.items() if field not in lacks]) else {}
        if tools:           # the conversation of an agent, which comes back with every step. A single question would pay for a cache nobody reads
            request |= {"tools": [*tools[:-1], {**tools[-1], "cache_control": _CACHED}], "cache_control": _CACHED}        # the tools are the same in every session, so the next one finds them there
            system = [*system[:-1], {**system[-1], "cache_control": _CACHED}] if system else system
            if tool_choice:
                request["tool_choice"] = {"type": tool_choice}
        if answer_as:
            from anthropic import transform_schema
            config["format"] = {"type": "json_schema", "schema": transform_schema(answer_as.model_json_schema())}
        return request | ({"output_config": config} if config else {}) | ({"system": system} if system else {})

    def _learn(self, said: str, sent: dict) -> None:
        """What a model of before does not know is left out from now on: that alone, because without the binding of the thoughts a current one would refuse every request after a cut."""
        from .llm import EFFORTS, nearest_effort, remember_effort
        if "signature" in said:
            return
        asked = (sent.get("output_config") or {}).get("effort")
        if asked and "effort" in said.lower():
            offered = [e for e in EFFORTS if e != asked and re.search(rf"\b{e}\b", said)]
            remember_effort(self, nearest_effort(asked, offered) if offered else "high" if asked in ("xhigh", "max") else "")
            return
        if what := next((what for what, named in _NOT_KNOWN.items() if named.search(said)), None):
            _lacks.setdefault(self.model_name, set()).add(what)
        elif "beta" in said.lower():
            _lacks.setdefault(self.model_name, set()).update(_BETAS)

    async def _events(self, messages, **kw):
        """The events of one reply."""
        client = self._client()
        while True:
            sent = self._request(messages, **kw)
            try:
                events = await client.beta.messages.create(**sent, stream=True)
                break
            except Exception as e:
                if getattr(e, "status_code", None) != 400:
                    raise
                self._learn(str(e), sent)
                if self._request(messages, **kw) == sent:         # it is about something else. When a request at its side has learnt it, this one is another now as well
                    raise
        async with events:
            try:
                async for e in events:
                    yield e
            except Exception as e:
                raise _with_status(e)

    async def _astream(self, messages, stop=None, run_manager=None, **kw):
        def piece(content, **more) -> ChatGenerationChunk:
            return ChatGenerationChunk(message=AIMessageChunk(content, **more))

        began, args, notes = None, {}, {}
        async for e in self._events(messages, **kw):
            if e.type == "message_start":
                began = e.message
            elif e.type == "content_block_start":
                b, at = e.content_block, e.index
                if b.type == "tool_use":
                    args[at] = [b.id, ""]
                    yield piece([{"type": "tool_use", "id": b.id, "index": at}], tool_call_chunks=[{"name": b.name, "args": "", "id": b.id, "index": at, "type": "tool_call_chunk"}])
                elif b.type == "redacted_thinking":
                    yield piece([{"type": b.type, "data": b.data, "index": at}])
                elif b.type == "thinking":
                    yield piece([{"type": "thinking", "thinking": "", "index": at}])
            elif e.type == "content_block_delta":
                d, at = e.delta, e.index
                if d.type == "text_delta":
                    yield piece([{"type": "text", "text": d.text, "index": at}])
                elif d.type == "input_json_delta":
                    args[at][1] += d.partial_json
                    yield piece("", tool_call_chunks=[{"name": None, "args": d.partial_json, "id": None, "index": at, "type": "tool_call_chunk"}])
                elif d.type == "thinking_delta":
                    notes[at] = notes.get(at, "") + d.thinking
                    if not BROKEN_OFF.startswith(notes[at]):          # until then it may be the line of the service itself, which no user is to see
                        yield piece([{"type": "thinking", "thinking": notes[at], "index": at}])
                        notes[at] = ""
                elif d.type == "signature_delta":
                    yield piece([{"type": "thinking", "signature": d.signature, "index": at}])
            elif e.type == "content_block_stop":
                if left := notes.pop(e.index, ""):
                    yield piece([{"type": "thinking", "thinking": left, "index": e.index}])
            elif e.type == "message_delta" and began:
                why = e.delta.stop_reason or ""
                cut = [name for name, text in args.values() if not is_json(text)]          # arguments come as they are written, and nobody else looks whether they are whole
                yield piece("", response_metadata={"finish_reason": _ENDS.get(why, why), "model_name": began.model, "id": began.id}, usage_metadata=_usage(began.usage, e.usage),
                            additional_kwargs={"cut_calls": cut} if cut else {})

    async def _agenerate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        whole = None
        async for piece in self._astream(messages, stop, None, **kw):
            whole = piece if whole is None else whole + piece
        if whole is None:
            raise ConnectionError("the server sent nothing")
        return ChatResult(generations=[ChatGeneration(message=message_chunk_to_message(whole.message))])

    def _generate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        return asyncio.run(self._agenerate(messages, stop, None, **kw))


def _with_status(e: Exception) -> Exception:
    """The error with the status it stands for."""
    if 200 <= (getattr(e, "status_code", None) or 0) < 400:
        body = getattr(e, "body", None)
        kind = (body.get("error") or {}).get("type") if isinstance(body, dict) else ""
        e.status_code = _LATE.get(kind or "", 500)      # type: ignore[attr-defined]
    return e


async def close_connections() -> None:
    for client in (_clients.pop(asyncio.get_running_loop(), None) or {}).values():
        await client.close()
