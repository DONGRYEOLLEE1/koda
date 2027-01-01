"""Model replies: how one is received, and what happens to those that cannot be used as they are.

Left alone, half a file is written as if it were whole, and a reply whose only tool call is broken JSON ends the work as if it were done.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.messages.ai import add_ai_message_chunks
from langchain_core.messages.utils import message_chunk_to_message

from ..prompts import note_text
from ..words import phrase
from ..transcript import has_answer, own_content, part_of, text_of
from .calls import tool_error

_CIRCLES = "circles"        # the finish reason of a reply that koda has broken off because it went round
_ROUND_CHARS = 4_000        # characters at the end of a reply that have to be one piece over and over
_PIECE_CHARS = 600          # characters the longest such piece may have, and how often koda looks
_KEPT_ARG_CHARS = 400       # characters that stay of each argument of a call that was cut
_NAME_CHARS = 64            # characters of a tool's name that every service takes
_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.S)
_NO_NAME = re.compile(r"[^A-Za-z0-9_-]+")


def _in_circles(text: str) -> bool:
    """Whether a text has come to say one thing over and over. Models get caught in it now and then, and on a slow server it takes many minutes until
    the output limit ends that."""
    end = text[-_ROUND_CHARS:]
    return len(end) == _ROUND_CHARS and any(end.startswith(end[n:]) for n in range(1, _PIECE_CHARS + 1))


async def receive(stream, on_token, on_phase, watch: bool = True) -> AIMessage:
    """One reply from the model, passed on piece by piece while it arrives. watch: it is broken off when its text or its arguments go in circles, see
    went_round(). Equal rows in a block of code can be meant."""
    chunks: list = []
    part = None
    thinking, told, written, args, look_at = 0, 0.0, "", "", _ROUND_CHARS
    async for chunk in stream:
        chunks.append(chunk)
        for call in getattr(chunk, "tool_call_chunks", None) or []:
            if name := call.get("name"):
                on_phase(f"tool:{name}")
            args += call.get("args") or ""
        if text := text_of(chunk.content, before=written, part=part):
            part = part_of(chunk.content)
            on_token(text)
            written += text
        elif isinstance(chunk, AIMessageChunk) and chunk.chunk_position != "last":      # thinking, or arguments of a call: a sign of life once a second
            thinking += 1
            if (now := time.monotonic()) - told >= 1.0:
                on_phase(f"think:{thinking}")
                told = now
        if watch and len(written) + len(args) >= look_at:
            look_at = len(written) + len(args) + _PIECE_CHARS
            if _in_circles(_BLOCK.sub("", written)) or _in_circles(args):
                if close := getattr(stream, "aclose", None):
                    await close()       # or the server would write on
                return AIMessage("", response_metadata={"finish_reason": _CIRCLES})
    if not chunks:
        return AIMessage("")
    message = chunks[-1]
    if isinstance(chunks[0], AIMessageChunk):
        message = message_chunk_to_message(add_ai_message_chunks(chunks[0], *chunks[1:]) if len(chunks) > 1 else chunks[0])
    if filtered(message):       # even a well-formed call may only be part of a filtered reply
        why = "\n\n" * bool(written) + phrase("answer.filtered")
        on_token(why)
        meta = {**message.response_metadata, "finish_reason": "content_filter"}
        return AIMessage(written + why, response_metadata=meta, usage_metadata=message.usage_metadata)
    return message


def broken_off(message, ends_well: bool = False) -> bool:
    """Whether the server gave up in the middle of a reply without an error. ends_well: this server says of every reply how it ended, so one without a
    word on it has none. Some servers never say."""
    if filtered(message):
        return False
    meta = getattr(message, "response_metadata", None) or {}
    if str(meta.get("id") or "").startswith("resp_"):       # the Responses API: its event for a failure gets lost on the way
        return not meta.get("status") or meta["status"] == "failed"
    finish = meta.get("finish_reason")
    return finish in ("insufficient_system_resource", "aborted", "error") or ends_well and not finish


def went_round(message) -> bool:
    """Whether koda has broken off the reply because it said the same thing over and over."""
    return (message.response_metadata or {}).get("finish_reason") == _CIRCLES


def filtered(message) -> bool:
    """Whether the service has broken off the reply because of what it says. To go on would only bring that again, and cost as much."""
    meta = getattr(message, "response_metadata", None) or {}
    return meta.get("finish_reason") == "content_filter" or "content_filter" in str(meta.get("incomplete_details") or "")


def was_cut(message) -> bool:
    meta = getattr(message, "response_metadata", None) or {}
    return not filtered(message) and (meta.get("finish_reason") == "length" or meta.get("status") == "incomplete")


def _shorten(args):
    """The model only needs to recognise its own cut call; the full text would fill the context for nothing."""
    if not isinstance(args, dict):
        return {}
    return {k: v[:_KEPT_ARG_CHARS] + "…(cut)" if isinstance(v, str) and len(v) > _KEPT_ARG_CHARS else v for k, v in args.items()}


@dataclass
class Sorted:
    """A reply taken apart. Everything that is stored goes back to a server later, so it has to be valid there: arguments as JSON, a result for every
    call, no empty message."""

    keep: AIMessage | None                                      # what joins the conversation
    calls: list[dict] = field(default_factory=list)             # to run
    answers: list[ToolMessage] = field(default_factory=list)    # to the calls that must not run
    note: str = ""                                              # what the model is told next
    bad: bool = False                                           # whether nobody can use it as it is


def _names(reply: AIMessage, tools) -> AIMessage:
    """Names no server would take back, made fit to be sent."""
    def fit(call: dict) -> dict:
        name = str(call.get("name") or "")
        name = name if name in tools else _NO_NAME.sub("_", name)[:_NAME_CHARS] or "unknown"
        return call if name == call.get("name") else {**call, "name": name}

    calls, broken = [fit(c) for c in reply.tool_calls], [fit(c) for c in reply.invalid_tool_calls or []]
    if calls == reply.tool_calls and broken == (reply.invalid_tool_calls or []):
        return reply
    return reply.model_copy(update={"tool_calls": calls, "invalid_tool_calls": broken, "content": own_content(reply)})


def _own_ids(calls: list[dict]) -> list[dict]:
    """The same calls, each with an id of its own. Some servers leave it out or use one twice, and then nobody could tell the results apart."""
    seen, out = set(), []
    for i, c in enumerate(calls):
        name = c.get("id") or f"call-{i}"
        while name in seen:
            name = f"{name}-{i}"
        seen.add(name)
        out.append(c if name == c.get("id") else {**c, "id": name})
    return out


def sort_out(reply: AIMessage, tools=()) -> Sorted:
    """tools: the names there are."""
    if went_round(reply):
        return Sorted(None, note=note_text("circles"), bad=True)
    reply = _names(reply, tools)
    # The block of a refusal comes without the id the Responses API expects back, and other servers do not know it, so it stays as plain words.
    if isinstance(reply.content, list) and any(isinstance(b, dict) and b.get("type") == "refusal" for b in reply.content):
        reply = reply.model_copy(update={"content": text_of(reply.content)})
    said = text_of(reply.content)
    cut, broken = was_cut(reply), list(reply.invalid_tool_calls or [])
    cut_ids = set(reply.additional_kwargs.get("cut_calls") or [])       # not every server says that it cut a reply
    refused = [c for c in reply.tool_calls if cut or c["id"] in cut_ids]
    if not (cut or refused or broken):
        calls = _own_ids(reply.tool_calls)
        if calls != reply.tool_calls:
            reply = reply.model_copy(update={"tool_calls": calls})
        return Sorted(reply if calls or said.strip() else None, calls=calls)
    if not reply.tool_calls and not broken:
        if has_answer(reply.content):
            return Sorted(reply, note=note_text("go_on"), bad=True)
        return Sorted(None, note=note_text("thought_too_long"), bad=True)
    names = _own_ids([*reply.tool_calls, *broken])
    whole, broken = names[:len(reply.tool_calls)], names[len(reply.tool_calls):]
    refused_at = {i for i, c in enumerate(reply.tool_calls) if c in refused}
    kept = [{**c, "args": _shorten(c["args"])} if i in refused_at else c for i, c in enumerate(whole)]
    emptied = [{"name": c.get("name") or "unknown", "args": {}, "id": c["id"], "type": "tool_call"} for c in broken]
    answers = [tool_error(whole[i], note_text("cut_call")) for i in sorted(refused_at)]
    answers += [tool_error(c, note_text("cut_call" if cut else "bad_json")) for c in broken]
    runnable = [c for i, c in enumerate(whole) if i not in refused_at]
    if any(c.get("name") == "ask_user" for c in (*refused, *broken)):
        # The provider may have lost the order relative to the broken question.
        answers.extend(tool_error(c, note_text("after_question")) for c in runnable)
        runnable = []
    extra = {k: v for k, v in reply.additional_kwargs.items() if k != "cut_calls"}
    # Without its usage: what the server counted was the whole reply, not what is kept of it.
    keep = reply.model_copy(update={"tool_calls": [*kept, *emptied], "invalid_tool_calls": [], "additional_kwargs": extra,
                                    "content": own_content(reply), "usage_metadata": None})
    return Sorted(keep, calls=runnable, answers=answers, bad=True)
