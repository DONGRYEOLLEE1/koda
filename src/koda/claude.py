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

HOST = "api.anthropic.com"
INSTALL = "Claude 를 쓰려면 anthropic 패키지가 필요합니다. koda 를 `[claude]` 와 함께 설치하세요: uv tool install \".[tui,claude]\""
_BETAS = ["thinking-display-updates-2026-08-18", "thinking-binding-controls-2026-08-01"]
_THINKING = {"type": "adaptive", "display": "updates", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}        # updates: what the model says between two calls comes as a thought with text in it. A real thought comes empty
_CACHED = {"type": "ephemeral"}
_ENDS = {"end_turn": "stop", "stop_sequence": "stop", "pause_turn": "stop", "tool_use": "tool_calls", "max_tokens": "length", "model_context_window_exceeded": "length", "refusal": "content_filter"}
_EMPTY = "(출력 없음)"
_LATE = {"overloaded_error": 529, "rate_limit_error": 429, "timeout_error": 504, "invalid_request_error": 400}        # an error inside a stream comes with the 200 the stream began with
_LEAST = 8_192              # tokens for a short answer: a thought comes in front of it, even of a yes or no
_NO_THOUGHT = re.compile(r"^(?!.*signature).*(?:adaptive|thinking|effort|display|block_binding)", re.I | re.S)
_older: set[str] = set()    # models that have refused it
_clients: WeakKeyDictionary = WeakKeyDictionary()       # event loop -> client. A connection belongs to the loop it was opened in, and every turn has its own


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
        elif text := b if isinstance(b, str) else b.get("text") or "":
            out.append({"type": "text", "text": text})
    return out


def _own(message: AIMessage) -> list[dict]:
    """A reply of the model as it was: its thoughts, words and calls in their order. tool_calls says what the calls are, because koda may have put one right; the content only says where they stood."""
    calls = {c["id"]: {"type": "tool_use", "id": c["id"], "name": c["name"], "input": c["args"]} for c in message.tool_calls}
    out = []
    for b in [{"type": "text", "text": message.content}] if isinstance(message.content, str) else message.content:
        kind = b.get("type") if isinstance(b, dict) else "text"
        if kind == "tool_use":
            if call := calls.pop(b.get("id"), None):
                out.append(call)
        elif kind == "thinking" and b.get("signature"):
            out.append({"type": "thinking", "thinking": b.get("thinking") or "", "signature": b["signature"]})
        elif kind == "redacted_thinking":
            out.append({"type": kind, "data": b["data"]})
        elif kind == "text" and (text := b if isinstance(b, str) else b.get("text") or "").strip():       # what another provider has written has no more than its words here
            out.append({"type": "text", "text": text})
    return [*out, *calls.values()]


def to_claude(messages) -> tuple[list[dict], list[dict]]:
    """(system, messages). Results and what follows them stand in one message of the user."""
    system, out = [], []
    for m in messages:
        if isinstance(m, SystemMessage):
            system += _blocks(m.content)
            continue
        if isinstance(m, AIMessage):
            role, blocks = "assistant", _own(m)
        elif isinstance(m, ToolMessage):
            role, blocks = "user", [{"type": "tool_result", "tool_use_id": m.tool_call_id, "content": _blocks(m.content) or _EMPTY, "is_error": m.status == "error"}]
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
        loop = asyncio.get_running_loop()
        if loop not in _clients:
            _clients[loop] = AsyncAnthropic(api_key=self.openai_api_key.get_secret_value(), base_url=self.openai_api_base, timeout=Timeout(self.request_timeout, connect=30.0))
        return _clients[loop].with_options(max_retries=self.max_retries)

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
        if method not in (None, "json_schema"):
            raise ValueError("Claude writes to a schema and is not made to call a tool")

        async def ask(messages, config=None):
            reply = await self.ainvoke(messages, config, answer_as=schema)
            return schema.model_validate_json(reply.text)
        return RunnableLambda(ask)

    def _request(self, messages, tools=None, tool_choice=None, answer_as=None, max_completion_tokens=None, **_) -> dict:
        system, told = to_claude(messages)
        effort = self.reasoning_effort if self.reasoning_effort not in ("", "none", "minimal") else "low"        # it always thinks
        request: dict = {"model": self.model_name, "max_tokens": max_completion_tokens or self.max_tokens, "messages": told, "thinking": _THINKING, "output_config": {"effort": effort}, "betas": _BETAS}
        if tools:           # the conversation of an agent, which comes back with every step. A single question would pay for a cache nobody reads
            request |= {"tools": [*tools[:-1], {**tools[-1], "cache_control": _CACHED}], "cache_control": _CACHED}        # the tools are the same in every session, so the next one finds them there
            system = [*system[:-1], {**system[-1], "cache_control": _CACHED}] if system else system
            if tool_choice:
                request["tool_choice"] = {"type": tool_choice}
        if answer_as:
            from anthropic import transform_schema
            request["output_config"] |= {"format": {"type": "json_schema", "schema": transform_schema(answer_as.model_json_schema())}}
        return request | ({"system": system} if system else {})

    async def _events(self, asked: dict):
        """The events of one reply. An older model that does not think in the way of the current ones is asked once more without it."""
        client, plain = self._client(), {"model", "max_tokens", "messages", "system", "tools", "tool_choice", "cache_control"}
        while True:
            now = {k: v for k, v in asked.items() if k in plain} if self.model_name in _older else asked
            if fmt := asked["output_config"].get("format"):
                now = {**now, "output_config": {**now.get("output_config", {}), "format": fmt}}
            try:
                events = await client.beta.messages.create(**now, stream=True)
                break
            except Exception as e:
                if getattr(e, "status_code", None) != 400 or self.model_name in _older or not _NO_THOUGHT.search(str(e)):
                    raise
                _older.add(self.model_name)
        async with events:
            try:
                async for e in events:
                    yield e
            except Exception as e:
                raise _with_status(e)

    async def _astream(self, messages, stop=None, run_manager=None, **kw):
        def piece(content, **more) -> ChatGenerationChunk:
            return ChatGenerationChunk(message=AIMessageChunk(content, **more))

        began, args = None, {}
        async for e in self._events(self._request(messages, **kw)):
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
                    yield piece([{"type": "thinking", "thinking": d.thinking, "index": at}])
                elif d.type == "signature_delta":
                    yield piece([{"type": "thinking", "signature": d.signature, "index": at}])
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
    if client := _clients.pop(asyncio.get_running_loop(), None):
        await client.close()
