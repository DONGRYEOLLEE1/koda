"""Chat Completions and Responses. Import the OpenAI adapter only when a request uses it."""
from __future__ import annotations

import os
from contextlib import aclosing
from typing import Any
from urllib.request import getproxies

import httpx
from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langchain_core.utils._merge import merge_lists
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models._client_utils import _default_socket_options

from .connections import clients
from .model_policy import BARE, THOUGHTS, NoReply, _fingerprint, ask, first_thought, is_json, model_key


def _thinking_of(piece) -> str:
    """The thinking in a reply or a piece of one. vLLM renamed the field to `reasoning`."""
    return piece.get("reasoning_content") or piece.get("reasoning") or ""


_NEEDED = {"model", "messages", "input", "tools", "tool_choice", "stream", "store", "response_format", "text", "text_format"}


class ReasoningChatOpenAI(ChatOpenAI):
    """ChatOpenAI knows what OpenAI documents. This adds what the other servers that speak like it need."""

    # Without its earlier thinking a model sees replies that did not think and stops thinking after a few steps, so what a server gives goes back to it.
    # DeepSeek even answers 400 when any earlier reply lacks the field, also one without a thought.
    thoughts_in_every_reply: bool = False
    auto_thinking_budget: int = 0       # only a default set by koda can be raised for a second try
    # How this server is asked for an answer in a given form: json_schema or function_calling.
    structured_method: str = "function_calling"
    # What the user should hear.
    tell: Any = None

    def with_structured_output(self, schema, *, method=None, **kwargs):
        return super().with_structured_output(schema, method=method or self.structured_method, **kwargs)

    def _create_chat_result(self, response, generation_info=None):
        result = super()._create_chat_result(response, generation_info)
        msg = getattr(response, "choices", None) and response.choices[0].message
        rc = getattr(msg, "reasoning_content", None) or _thinking_of(getattr(msg, "model_extra", None) or {})
        if rc and result.generations:
            result.generations[0].message.additional_kwargs["reasoning_content"] = rc
        return result

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        gen = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        choices = chunk.get("choices") or []
        if gen is not None and choices and isinstance(gen.message, AIMessageChunk):
            rc = _thinking_of(choices[0].get("delta") or {})
            if rc:          # strings in additional_kwargs are joined when the chunks are
                gen.message.additional_kwargs["reasoning_content"] = rc
        return gen

    async def _astream(self, *args, **kwargs):
        """LangChain closes unfinished JSON while it merges the chunks and drops the raw text, so half a file would look like a complete call. The ids of such calls are kept in additional_kwargs["cut_calls"]."""
        send = super()._astream

        async def opened(left_out: tuple):
            stream = send(*args, left_out=left_out, **kwargs)
            return stream, await anext(stream, None)

        stream, generation = await self._ask(opened, args[0], kwargs)
        if generation is None:
            raise NoReply
        raw: list = []
        async with aclosing(stream):
            while generation is not None:
                if pieces := getattr(generation.message, "tool_call_chunks", None):
                    raw = merge_lists(raw, [dict(c) for c in pieces])       # LangChain's own merge, which also keeps calls apart that share an index
                yield generation
                generation = await anext(stream, None)
        if cut := [c["id"] for c in raw if not is_json(c.get("args") or "")]:
            yield ChatGenerationChunk(message=AIMessageChunk(content="", additional_kwargs={"cut_calls": cut}))

    async def _agenerate(self, *args, **kwargs):
        send = super()._agenerate
        return await self._ask(lambda left_out: send(*args, left_out=left_out, **kwargs), args[0], kwargs)

    def _ask(self, send, messages, kwargs):
        said = {"temperature": self.temperature is not None, "reasoning_effort": self.reasoning_effort}
        limit = "max_output_tokens" if self.use_responses_api else "max_tokens"         # the last to go, because some models find no end without it
        extra = kwargs.get("extra_body", self.extra_body)
        optional = (*(name for name, here in said.items() if here), *(extra or ()), limit)
        kind = (model_key(self), self.temperature, self.reasoning_effort, _fingerprint(extra))
        forced = bool(kwargs.get("response_format")) or kwargs.get("tool_choice") not in (None, "auto", "none")
        return ask(send, kind, optional, forced, self.tell, first_thought(messages))

    def _get_request_payload(self, input_, *, stop=None, left_out=(), **kwargs):
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        if "messages" in payload:           # chat completions
            payload["messages"] = self._as_wanted(payload["messages"], self._convert_input(input_).to_messages(), left_out == BARE)
            if limit := payload.pop("max_completion_tokens", None):         # OpenAI's new name for it, which many servers do not know
                payload["max_tokens"] = limit
        elif left_out == BARE or {THOUGHTS, "reasoning_effort"} & {*left_out}:         # a service refuses the thoughts of another model, and items it no longer has
            payload["input"] = [{k: v for k, v in item.items() if k != "id"} for item in payload["input"] if item.get("type") != "reasoning"]
        if left_out == BARE:
            return {k: v for k, v in payload.items() if k in _NEEDED}
        gone = {*left_out, *(("reasoning",) if "reasoning_effort" in left_out else ())}
        extra = {k: v for k, v in (payload.pop("extra_body", None) or {}).items() if k not in gone}
        return {k: v for k, v in payload.items() if k not in gone} | ({"extra_body": extra} if extra else {})

    def _as_wanted(self, sent: list[dict], told: list, bare: bool) -> list[dict]:
        """The messages with the thoughts of the model, and a word of the assistant between the result of a tool and the user, as some templates want it."""
        out, thinks = [], self.thoughts_in_every_reply
        for message, said in zip(sent, told, strict=True):
            if message["role"] == "user" and out and out[-1]["role"] == "tool":
                out.append({"role": "assistant", "content": "...", **({"reasoning_content": ""} if thinks else {})})
            if message["role"] == "assistant":
                thought = said.additional_kwargs.get("reasoning_content") or ""
                thinks = thinks or bool(thought) and not bare           # from the first one on, so that the beginning of the conversation never changes
                if thinks:
                    message["reasoning_content"] = thought
            out.append(message)
        return out


def _client() -> httpx.AsyncClient | None:
    """LangChain builds its own client when an explicit proxy is set or no loop is running."""
    if os.environ.get("OPENAI_PROXY"):
        return None
    try:
        pool = clients()
    except RuntimeError:
        return None
    if pool.http is None:
        # httpx follows system proxies only with its own transport.
        own = {} if getproxies() else {"transport": httpx.AsyncHTTPTransport(socket_options=_default_socket_options())}
        pool.http = httpx.AsyncClient(timeout=None, follow_redirects=True, **own)
    return pool.http
