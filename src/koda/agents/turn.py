"""One request from the user to a settled answer.

An agent stops as soon as a reply contains no tool call. Whether that was a good place to stop is decided here and nowhere else: the checks look at the result in order, and the first that objects adds a note to the same conversation and the agent goes on with everything it has read, changed and run. Each check may object once.
"""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from ..prompts import load_prompt
from ..notes import REPORT, note, request_index
from .streaming import AgentResult, astream_agent
from .toollog import ToolLog


@dataclass
class Turn:
    task: str
    messages: list                                          # the one transcript; every continuation extends it
    log: ToolLog
    objections: list[str] = field(default_factory=list)     # checks that sent the agent back
    verdict: str | None = None
    verify_detail: str = ""

    @property
    def tool_calls(self) -> int:
        """Tool calls the model asked for in this turn, run or not. A call the user declined is not the same as no attempt."""
        return sum(len(getattr(m, "tool_calls", None) or []) for m in self.messages[request_index(self.messages) + 1:])


@dataclass(frozen=True)
class Check:
    name: str
    run: Callable[[Turn, AgentResult], Awaitable[str]]      # the note for the model, or "" when the answer may stand
    phase: str = ""                                         # shown to the user when the agent is sent back


async def _answered(turn: Turn, result: AgentResult) -> str:
    return load_prompt("empty_retry") if result.empty else ""


async def _used_a_tool(turn: Turn, result: AgentResult) -> str:
    return load_prompt("no_tool_retry") if turn.tool_calls == 0 else ""


ANSWERED = Check("empty", _answered)
USED_A_TOOL = Check("no_tool", _used_a_tool, "retry:도구 미사용")


async def settle(agent, turn: Turn, checks: list[Check], on_token, on_phase, config=None) -> AgentResult:
    best: AgentResult | None = None     # the last answer with text: a continuation that breaks or says nothing must not lose it
    while True:
        try:
            result = await astream_agent(agent, turn.messages, on_token, config, on_event=on_phase)
        except Exception as e:
            if best is None:
                raise
            on_phase(f"이어서 진행하지 못함({type(e).__name__}). 앞의 답을 쓴다")
            return best
        turn.messages = result.messages or turn.messages
        if result.empty and best is not None:
            result.answer = best.answer
        elif result.empty and ANSWERED.name in turn.objections and REPORT not in turn.objections:
            # The work may be done and only the report missing. The same agent writes it, without further tool calls.
            _send_back(turn, REPORT, load_prompt("empty_recover"))
            continue
        if not result.empty:
            best = result
        for check in checks:
            text = await check.run(turn, result)
            if text and check.name not in turn.objections:
                if check is USED_A_TOOL:        # a claim without any work is nothing to fall back on
                    best = None
                on_phase(check.phase or f"retry:{result.empty_reason or check.name}")
                _send_back(turn, check.name, text)
                break
        else:
            return result


def _send_back(turn: Turn, kind: str, text: str) -> None:
    turn.objections.append(kind)
    messages = list(turn.messages)
    if messages and messages[-1].type == "ai" and not messages[-1].text.strip() and not messages[-1].tool_calls:
        messages.pop()          # some servers refuse an assistant message that says nothing
    turn.messages = [*messages, note(kind, text)]
