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

from ..transcript import own_content, part_of, text_of
from .calls import tool_error

_CUT_CALL = ("오류: 응답이 출력 한도에서 잘려 이 도구 호출은 실행하지 않았다. 파일은 바뀌지 않았다. "
             "내용을 나눠라: write_file 로 앞부분을 먼저 만들고, 나머지는 patch_file 의 파일 끝 삽입이나 edit_file 로 이어 붙여라.")
_BAD_JSON = "오류: 도구 인자가 올바른 JSON 이 아니라 실행하지 않았다({error}). 따옴표와 역슬래시를 이스케이프해 같은 호출을 다시 하라."
GO_ON = "(koda: 답이 출력 한도에서 잘렸다. 같은 내용을 되풀이하지 말고 끊긴 자리부터 이어서 써라.)"
_THOUGHT_TOO_LONG = "(koda: 생각이 출력 한도를 다 써서 답도 도구 호출도 나오지 않았다. 다음 한 단계만 짧게 정하고 바로 도구를 호출하거나 답하라.)"
_ENDLESS = "endless"        # as the finish reason of a reply that koda has broken off
_TOO_MUCH_TEXT = "(koda: 방금 응답은 버렸다. 생각을 답에 길게 늘어놓았고 끝날 기미가 없었다. 더 따지지 말고, 지금 아는 것으로 다음 한 단계를 정해 바로 도구를 호출하라. 정말 할 수 없는 일이면 무엇이 왜 안 되는지 짧게 답하라. 사용자가 청한 긴 글이나 코드를 쓰던 중이었으면 처음부터 다시 써라.)"
_IN_CIRCLES = "circles"     # ... because it said the same thing over and over
_SAME_AGAIN = "(koda: 방금 응답은 같은 말이 끝없이 되풀이되어 끊고 버렸다. 지금 할 일로 돌아가 다음 도구를 호출하거나, 처음부터 다시 짧게 답하라. 사용자가 그런 되풀이를 청한 것이면 다시 써라.)"
_ARGS_IN_CIRCLES = "args"   # ... or wrote the same thing over and over into a tool call
_SAME_ARGS = "(koda: 방금 도구 호출은 같은 글이 끝없이 되풀이되어 끊고 버렸다. 아무것도 실행되지 않았고 바뀐 파일도 없다. 되풀이되던 부분을 빼고 다시 호출하라. 같은 줄이 정말 그만큼 필요하면 그것을 만드는 짧은 명령을 실행하라.)"
_ENOUGH = "enough"          # ... and it was to stand all the same
_FILTERED = "(koda: 모델 서비스의 내용 필터가 여기서 답을 끊었다. 요청을 다르게 적거나 다른 모델을 써야 한다.)"
_ROUND, _ROUNDS, _ROUND_CHARS = 600, 4, 600         # characters one round of it may have, how many there are at least, characters in all
_LOOK_EVERY = 500           # characters of a tool call. None of 3,064 recorded ones repeats a piece for as long as _ROUND_CHARS, but a file can have equal rows, so it is let go on for MAYBE_CHARS
MAYBE_CHARS, WANTED_CHARS = 4_000, 12_000           # what the user has asked for ends by itself, so a second try has this much room to do so. As much as somebody may have asked for
_BLOCK = re.compile(r"```.*?(?:```|\Z)", re.S)
_AS_IF_SENT_AGAIN = "again"
_ITSELF = r"(?:message|request|question|instruction|prompt|task|command|thing)s?\b"
# How such a thought begins, see believes_again(). It has to be the message that came again, and not what the message asks for: "run the tests again", "a resend button". The pattern found all 61 of them among 9,396 recorded thoughts, and no other.
_SENT_AGAIN = re.compile(rf"""(?:\A|[.!?:;)\n]\s+)\W*(?:(?:oops|hmm+|wait|oh|ok(?:ay)?|so|now|but|alright|well)\b\W*)*the\ user\b(?:\s+(?:has|have|had|is|was|just|now|simply|apparently|already|keeps?|again))*\s+
    (?:(?:repeat(?:s|ed|ing)|re-?s(?:en[dt]s?|ending|ubmit\w*))\s+(?:["“'‘]|(?:the|this|that|their|his|her|its|an?|my)\s+(?:(?:same|exact|very|previous|original|earlier|first|last|identical)\s+)*{_ITSELF})
     |(?:sen[dt]|sending|ask(?:ed|ing)|sa(?:id|ying)|typed|wrote)\s+(?:(?:me|us)\s+)?(?:again\b(?!\s+(?:to|for|with|about|if|whether|that|how|why|what|when|where|which|who)\b)
       |(?:the|this|that)\s+(?:exact\s+|very\s+)?same\s+(?:exact\s+)?{_ITSELF}(?:\s+(?:again|for\ the|once|twice|over|\w+\ times)\b|\s*[.:;,"(\n]|\s*$)
       |["“'‘][^\n]{{0,200}}?["”'’][\s.,]*(?:\([^)\n]*\)\s*)?for\ the\ (?:second|third|fourth|fifth|\d+(?:nd|rd|th))\ time\b))""", re.I | re.X)
_FIRST_WORDS, _BEHIND = 240, 8          # characters of a thought in which it says so, and how many have to stand behind it while it is written: "asked again" can go on with "to run the build"
_KEPT_ARG_CHARS = 400
_NO_NAME = re.compile(r"[^A-Za-z0-9_-]+")


def _in_circles(text: str, chars: int = _ROUND_CHARS) -> bool:
    """Whether a text has come to say one thing over and over, for at least so many characters. Models get caught in it now and then, and only the output limit would end that, minutes later."""
    tail = text[-max(chars + _ROUND, _ROUND * _ROUNDS):]
    return len(tail) >= chars and any(tail.endswith(tail[-n:] * max(_ROUNDS, -(-chars // n))) for n in range(1, _ROUND + 1))


async def receive(stream, on_token, on_phase, most: int = 0, circles: int = 0, stands: bool = False, alone: bool = False) -> AIMessage:
    """One reply from the model, passed on piece by piece while it arrives. It is broken off, see endless(), when its text outside of code blocks grows longer than most characters before a call, or goes in circles and has more than so many. So does a tool call that writes one thing over and over. stands: a text that has gone in circles is kept as it is and not dropped. alone: nobody has spoken since the model did, so a thought that begins with it, see believes_again(), is broken off as well."""
    async def leave(why: str) -> AIMessage:
        if close := getattr(stream, "aclose", None):
            await close()       # or the server would write on
        return AIMessage("", response_metadata={"finish_reason": why})

    chunks: list = []
    part = None
    thinking, told, written, look_at, called, thought, args, unread = 0, 0.0, "", _ROUND_CHARS, False, "", "", 0
    async for chunk in stream:
        chunks.append(chunk)
        for call in getattr(chunk, "tool_call_chunks", None) or []:
            called = True
            if name := call.get("name"):
                on_phase(f"tool:{name}")
            if piece := call.get("args"):
                args, unread = (args + piece)[-WANTED_CHARS - _ROUND:], unread + len(piece)
                if unread >= _LOOK_EVERY:
                    unread = 0
                    if _in_circles(args, max(circles, MAYBE_CHARS)):
                        return await leave(_ARGS_IN_CIRCLES)
        if text := text_of(chunk.content, before=written, part=part):
            part = part_of(chunk.content)
            on_token(text)
            written += text
            if len(written) >= look_at and not called and not getattr(chunk, "tool_calls", None):
                prose = _BLOCK.sub("", written)
                if why := _ENDLESS if 0 < most < len(prose) else _IN_CIRCLES if len(prose) > circles and _in_circles(prose) else "":
                    dropped = await leave(why)
                    return AIMessage(written, response_metadata={"finish_reason": _ENOUGH}) if why == _IN_CIRCLES and stands else dropped
                look_at = len(written) + 300
        elif isinstance(chunk, AIMessageChunk) and chunk.chunk_position != "last":      # thinking, or arguments of a call: a sign of life once a second
            thinking += 1
            if alone and len(thought) < _FIRST_WORDS and (more := thought_of(chunk)):
                thought += more
                if (found := _SENT_AGAIN.search(thought[:_FIRST_WORDS])) and len(thought) >= found.end() + _BEHIND:
                    return await leave(_AS_IF_SENT_AGAIN)
            if (now := time.monotonic()) - told >= 1.0:
                on_phase(f"think:{thinking}")
                told = now
    if not chunks:
        return AIMessage("")
    if not isinstance(chunks[0], AIMessageChunk):       # a model that does not stream
        return chunks[-1]
    message = message_chunk_to_message(add_ai_message_chunks(chunks[0], *chunks[1:]) if len(chunks) > 1 else chunks[0])
    if filtered(message) and not message.tool_calls:
        why = f"\n\n{_FILTERED}" if written else _FILTERED
        on_token(why)
        return AIMessage(written + why, response_metadata={**message.response_metadata, "finish_reason": "content_filter"}, usage_metadata=message.usage_metadata)
    return message


def broken_off(message, ends_well: bool = False) -> bool:
    """Whether the server gave up in the middle of a reply without an error. ends_well: this server says of every reply how it ended, so one without a word on it has none. Some servers never say."""
    meta = getattr(message, "response_metadata", None) or {}
    if str(meta.get("id") or "").startswith("resp_"):       # the Responses API: its event for a failure gets lost on the way
        return not meta.get("status") or meta["status"] == "failed"
    finish = meta.get("finish_reason")
    return finish in ("insufficient_system_resource", "aborted", "error") or ends_well and not finish


def _reason(message) -> str:
    return (getattr(message, "response_metadata", None) or {}).get("finish_reason") or ""


def thought_of(message) -> str:
    return (getattr(message, "additional_kwargs", None) or {}).get("reasoning_content") or ""


def believes_again(message) -> bool:
    """Whether the model thinks, in the middle of its work, that the user has sent the request once more. It does so in one step of 150, then does finished work anew or answers that there is nothing left to do, and with such a thought in the conversation it comes back in every second step."""
    return _reason(message) == _AS_IF_SENT_AGAIN or bool(_SENT_AGAIN.search(thought_of(message)[:_FIRST_WORDS]))


def says_its_end(meta: dict | None) -> bool | None:
    """Whether the server has said how this reply ended. None when koda has broken it off, which says nothing about the server."""
    reason = (meta or {}).get("finish_reason")
    return None if reason in (_ENDLESS, _IN_CIRCLES, _ARGS_IN_CIRCLES, _ENOUGH, _AS_IF_SENT_AGAIN) else bool(reason)


def endless(message) -> bool:
    """Whether koda has done so because there was no end to it. A model whose thought ran into its limit can go on thinking in the text, page after page, until the output limit ends it."""
    return _reason(message) in (_ENDLESS, _IN_CIRCLES, _ARGS_IN_CIRCLES)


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
    return {k: v[:_KEPT_ARG_CHARS] + "…(잘림)" if isinstance(v, str) and len(v) > _KEPT_ARG_CHARS else v for k, v in args.items()}


@dataclass
class Sorted:
    """A reply taken apart. Everything that is stored goes back to a server later, so it has to be valid there: arguments as JSON, a result for every call, no empty message."""

    keep: AIMessage | None                                      # what joins the conversation
    calls: list[dict] = field(default_factory=list)             # to run
    answers: list[ToolMessage] = field(default_factory=list)    # to the calls that must not run
    note: str = ""                                              # what the model is told next
    bad: bool = False
    circles: bool = False                                       # dropped, because it said the same thing over and over


def _names(reply: AIMessage, tools) -> AIMessage:
    """functions.read_file, and names no server would take back, made fit to be sent."""
    def fit(call: dict) -> dict:
        name = str(call.get("name") or "")
        name = name if name in tools else _NO_NAME.sub("_", name.removeprefix("functions."))[:64] or "unknown"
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


def sort_out(reply: AIMessage, tools=(), circled: bool = False, stands: bool = False) -> Sorted:
    """tools: the names there are. circled: the last try went in circles. stands: this one may."""
    if endless(reply):
        why = _reason(reply)
        return Sorted(None, note={_IN_CIRCLES: _SAME_AGAIN, _ARGS_IN_CIRCLES: _SAME_ARGS}.get(why, _TOO_MUCH_TEXT), bad=True, circles=why != _ENDLESS)
    reply = _names(reply, tools)
    if isinstance(reply.content, list) and any(isinstance(b, dict) and b.get("type") == "refusal" for b in reply.content):      # its block comes without the id the Responses API expects back, and other servers do not know it, so it stays as plain words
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
        if _in_circles(_BLOCK.sub("", said)) or not circled and _in_circles(said):      # to go on where it was cut would be to go round once more. Equal rows in a block can be meant, and then they come again
            return Sorted(reply) if stands else Sorted(None, note=_SAME_AGAIN, bad=True, circles=True)
        return Sorted(reply, note=GO_ON, bad=True) if said.strip() else Sorted(None, note=_THOUGHT_TOO_LONG, bad=True)
    names = _own_ids([*reply.tool_calls, *broken])
    whole, broken = names[:len(reply.tool_calls)], names[len(reply.tool_calls):]
    refused_at = {i for i, c in enumerate(reply.tool_calls) if c in refused}
    kept = [{**c, "args": _shorten(c["args"])} if i in refused_at else c for i, c in enumerate(whole)]
    emptied = [{"name": c.get("name") or "unknown", "args": {}, "id": c["id"], "type": "tool_call"} for c in broken]
    answers = [tool_error(whole[i], _CUT_CALL) for i in sorted(refused_at)]
    answers += [tool_error(c, _CUT_CALL if cut else _BAD_JSON.format(error=str(c.get("error") or "파싱 실패")[:160])) for c in broken]
    extra = {k: v for k, v in reply.additional_kwargs.items() if k != "cut_calls"}
    # Without its usage: what the server counted was the whole reply, not what is kept of it.
    keep = reply.model_copy(update={"tool_calls": [*kept, *emptied], "invalid_tool_calls": [], "additional_kwargs": extra, "content": own_content(reply), "usage_metadata": None})
    return Sorted(keep, calls=[c for i, c in enumerate(whole) if i not in refused_at], answers=answers, bad=True)
