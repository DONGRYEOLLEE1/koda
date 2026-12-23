from __future__ import annotations

import json
import re

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately

from ..config import MAX_OUTPUT_TOKENS, OUTPUT_ROOM
from ..llm import is_overflow, output_limit, remember_output_limit
from ..notes import note, note_kind, request_index
from .tool_calls import own_content

# 스키마 크기를 재지 못할 때만 쓰는 폴백. 실측이 원칙이다.
DEFAULT_TOOLS_RESERVE = 4000
# Cut deep once instead of a little on every call: each cut makes a local server read the prompt again from there.
_GOAL = 0.55
_KEEP_CHARS = 240


def _msg_text(m) -> str:
    c = getattr(m, "content", "") or ""
    if isinstance(c, list):  # 멀티모달 content block 리스트
        return " ".join(b.get("text", "") for b in c if isinstance(b, dict))
    return c if isinstance(c, str) else str(c)


# 문자 단위 파이썬 루프는 1M 규모 히스토리에서 호출당 0.2초를 먹는다(정규식은 0.046초). 판정 범위와 결과는 동일하다.
_CJK_RE = re.compile("[\u3040-\u9fff\uac00-\ud7a3\uf900-\ufaff]")


def _thinking_text(m) -> str:
    return (getattr(m, "additional_kwargs", None) or {}).get("reasoning_content") or ""


def _count_tokens(messages) -> int:
    """CJK 보정 토큰 추정. count_tokens_approximately 는 한/중/일을 ~2x 과소평가하고 reasoning_content 를 세지 않아 트림 누락→400 크래시를 부른다."""
    base = count_tokens_approximately(messages)
    thinking = [_thinking_text(m) for m in messages]
    cjk = sum(_CJK_RE.subn("", _msg_text(m) + t)[1] for m, t in zip(messages, thinking))
    return base + sum(map(len, thinking)) // 4 + cjk // 3


def tool_schema_tokens(tools, default: int = DEFAULT_TOOLS_RESERVE) -> int:
    """바인딩된 도구 스키마가 프롬프트에서 차지하는 토큰(실측).

    고정 예약값은 MCP 서버를 붙이면 크게 빗나간다 — 도구 44개는 약 12k, 74개는 약 61k 로,
    4,000 으로 가정하면 트림이 통과시킨 요청이 서버에서 컨텍스트 초과로 거절된다(#91).
    도구가 아예 없으면 0 이고, 스키마 변환에 실패했을 때만 default 로 물러선다.
    """
    if not tools:
        return 0
    try:
        from langchain_core.utils.function_calling import convert_to_openai_tool
        schema = json.dumps([convert_to_openai_tool(t) for t in tools], ensure_ascii=False)
    except Exception:
        return default
    return _count_tokens([HumanMessage(schema)])


def _brief(value):
    if isinstance(value, str):
        return value[:_KEEP_CHARS] + "…" if len(value) > _KEEP_CHARS else value
    if isinstance(value, list):
        return [_brief(v) for v in value]
    return {k: _brief(v) for k, v in value.items()} if isinstance(value, dict) else value


def _shorten(m):
    """An old step reduced to its trace: which call was made and how its result began. The model can look again if it needs more."""
    if isinstance(m, ToolMessage):
        text = _msg_text(m)
        if len(text) <= _KEEP_CHARS:
            return m
        return m.model_copy(update={"content": f"{text[:_KEEP_CHARS]}…\n(koda: 오래된 결과라 줄였다. 전체 {len(text)}자. 필요하면 다시 확인하라)"})
    if isinstance(m, AIMessage):
        extra = {k: v for k, v in m.additional_kwargs.items() if k != "reasoning_content"}
        return m.model_copy(update={"tool_calls": [{**c, "args": _brief(c["args"])} for c in m.tool_calls], "additional_kwargs": extra, "content": own_content(m), "usage_metadata": None})
    return m


class HistoryTrimMiddleware(AgentMiddleware):
    """Keeps every request inside the context window and leaves room for the reply.

    The size of a prompt is what the server counted for the last reply plus an estimate of what was added since. The estimate alone was up to 2.7 times too low once thinking is sent back. When the window fills, old steps are shortened and, if that is not enough, dropped; the user's request and the newest step always stay.
    """

    def __init__(self, max_prompt_tokens: int = 16000, tools_reserve: int = DEFAULT_TOOLS_RESERVE,
                 output_reserve: int = OUTPUT_ROOM, max_output: int = MAX_OUTPUT_TOKENS):
        """max_prompt_tokens: 프롬프트와 응답을 합친 상한. tools_reserve: 도구 스키마 몫(specs.build 가 실측값을 넘긴다). output_reserve: 응답 자리로 늘 비워 두는 양. max_output: 자리가 넉넉할 때의 응답 상한."""
        super().__init__()
        self._max = max_prompt_tokens
        self._tools = tools_reserve
        self._room = output_reserve
        self._max_output = max_output
        self._learnt = False        # the model refused the limit it was built with
        self._reset()

    def _reset(self) -> None:
        self._short = self._gone = 0      # messages before these positions are shortened / dropped; both only grow during a run
        self._after_cut = (0, 0)          # (messages, size) at the last cut. What the server counted before it no longer holds

    def before_agent(self, state, runtime):
        messages = (state or {}).get("messages") or []
        if not (messages and note_kind(messages[-1])):
            self._reset()

    async def abefore_agent(self, state, runtime):
        self.before_agent(state, runtime)

    def _system_tokens(self, request) -> int:
        sm = getattr(request, "system_message", None)
        if sm is None:
            return 0
        text = sm if isinstance(sm, str) else getattr(sm, "content", "") or ""
        try:
            return _count_tokens([SystemMessage(str(text))])
        except Exception:
            return len(str(text)) // 3   # 폴백도 CJK 보수측(3 chars/token)

    def _view(self, msgs: list) -> list:
        """What is sent: the stored conversation is never changed."""
        if not self._short and not self._gone:
            return msgs
        keep = request_index(msgs)
        # What koda last sent the agent back for. Without it the agent no longer knows what is left to do.
        objection = next((i for i in range(len(msgs) - 1, keep, -1) if note_kind(msgs[i]) in ("verify", "no_tool", "empty")), -1)
        out = []
        for i, m in enumerate(msgs):
            if i < self._gone and i not in (keep, objection):
                continue
            out.append(_shorten(m) if i < self._short and i != keep else m)
            if i == keep and self._gone > keep:
                out.append(note("omitted", f"(koda: 이 요청에서 앞서 진행한 메시지 {self._gone - keep - 1}건은 길이 때문에 뺐다. 필요하면 다시 확인하라.)"))
        return out

    def _estimate(self, request, view) -> int:
        return self._system_tokens(request) + self._tools + _count_tokens(view)

    def _used(self, request, view, msgs) -> tuple[int, bool]:
        """(size of the prompt, whether a server's count is behind it)"""
        since, size = self._after_cut
        for i in range(len(view) - 1, len(view) - 1 - (len(msgs) - since), -1):
            usage = getattr(view[i], "usage_metadata", None)
            if usage and usage.get("input_tokens"):
                return usage["input_tokens"] + (usage.get("output_tokens") or 0) + _count_tokens(view[i + 1:]), True
        return (size + _count_tokens(msgs[since:]), True) if since else (self._estimate(request, view), False)

    @staticmethod
    def _steps(msgs: list) -> list[int]:
        """Positions where a step starts and something other than the request lies before it. Cutting only here keeps every tool result with its call; the newest step is never cut."""
        keep = request_index(msgs)
        starts = [i for i, m in enumerate(msgs) if not isinstance(m, ToolMessage)]
        last_call = next((i for i in reversed(starts) if isinstance(msgs[i], AIMessage) and msgs[i].tool_calls), len(msgs) - 1)
        return [i for i in starts if i > (0 <= keep < i) and i <= last_call]

    def _cut(self, request, msgs: list, used: int, target: float) -> tuple[list, int]:
        view = self._view(msgs)
        scale = used / max(1, self._estimate(request, view))
        for name in ("_short", "_gone"):
            for at in self._steps(msgs):
                if at <= getattr(self, name) or used <= target:
                    continue
                setattr(self, name, at)
                view = self._view(msgs)
                used = int(self._estimate(request, view) * scale)
        self._after_cut = len(msgs), used
        return view, used

    def _fit(self, request, overflowed: bool = False):
        msgs = list(request.messages)
        view = self._view(msgs)
        used, counted = self._used(request, view, msgs)
        limit = max(2000, self._max - self._room)
        fixed = min(limit, self._system_tokens(request) + self._tools)      # the part no cut can touch
        if overflowed:      # the window is smaller than believed, so only the size that was refused is a safe measure
            view, used = self._cut(request, msgs, used, min(limit, used) * 0.5)
        elif used > limit:
            view, used = self._cut(request, msgs, used, fixed + (limit - fixed) * _GOAL)
        if self._short or self._gone:
            request = request.override(messages=view)
        # An estimate can be a quarter too low. Many servers refuse a request whose prompt and reply together do not fit.
        free = max(self._max - int(used * (1.03 if counted else 1.3)) - 512, min(self._room, self._max - used - 512))
        return self._allow(request, min(free, self._room) if overflowed else free)

    def _allow(self, request, tokens: int):
        """Limits the reply. max_completion_tokens reaches both the Chat Completions and the Responses API."""
        settings = getattr(request, "model_settings", None)
        if settings is None or (tokens >= self._max_output and not self._learnt):
            return request
        return request.override(model_settings={**settings, "max_completion_tokens": max(1024, min(tokens, self._max_output))})

    def _again(self, request, error: Exception):
        """The request to send after a refusal, or None when repeating it cannot help."""
        if is_overflow(error):
            return self._fit(request, overflowed=True)
        if limit := output_limit(error, self._max_output):      # this model writes less per reply than koda asked for
            remember_output_limit(request.model, limit)
            self._max_output, self._learnt = limit, True
            return self._fit(request)
        return None

    def wrap_model_call(self, request, handler):
        try:
            return handler(self._fit(request))
        except Exception as e:
            again = self._again(request, e)
            if again is None:
                raise
        return handler(again)

    async def awrap_model_call(self, request, handler):
        try:
            return await handler(self._fit(request))
        except Exception as e:
            again = self._again(request, e)
            if again is None:
                raise
        return await handler(again)
