"""A scripted model behind the real loop: every reply, failure and odd ending can be played, and every request is checked."""
from __future__ import annotations

import asyncio
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from pydantic import PrivateAttr

from koda.agent.run import Agent
from koda.agent.toollog import ToolLog
from koda.agent.verify import Name, Grounds, LaterVerdict
from koda.notes import note_kind
from koda.workspace import Workspace


def calls(*items, finish="tool_calls", text="", **extra) -> AIMessage:
    """A reply with tool calls: calls(("read_file", {"path": "a"}), ...)."""
    return AIMessage(text, tool_calls=[{"name": n, "args": a, "id": f"{n}-{i}-{id(items)}"} for i, (n, a) in enumerate(items)],
                     response_metadata={"finish_reason": finish}, additional_kwargs=extra)


def says(text, finish="stop", **extra) -> AIMessage:
    return AIMessage(text, response_metadata={"finish_reason": finish}, additional_kwargs=extra)


def check_request(messages) -> None:
    """What every server insists on: each call has exactly one result right after it, and no result comes without a call."""
    open_calls: list[str] = []
    kinds = [m.type for m in messages]
    assert kinds[0] == "system" and "system" not in kinds[1:], "the system message is not the first"
    assert not any(a == b == "human" for a, b in zip(kinds, kinds[1:])), "two messages in the user's place in a row"
    for m in messages:
        if isinstance(m, ToolMessage):
            assert m.tool_call_id in open_calls, f"result without a call: {m.tool_call_id}"
            open_calls.remove(m.tool_call_id)
            continue
        assert not open_calls, f"calls without a result: {open_calls}"
        if isinstance(m, AIMessage):
            assert m.text.strip() or m.tool_calls, "an assistant message that says nothing"
            open_calls = [c["id"] for c in m.tool_calls]
    assert not open_calls, f"calls without a result: {open_calls}"


class ScriptedModel(BaseChatModel):
    """steps: AIMessage, Exception, or a function of the messages that returns one of them. The last step repeats."""

    steps: list
    work: bool = True           # what the judge of an answer without tools says: the request asks for work ...
    unseen: bool = False        # ... or the answer names facts nobody has looked at
    verdicts: list = ["pass"]
    structured: bool = True     # False: a server without structured output
    _requests: list = PrivateAttr(default_factory=list)
    _options: list = PrivateAttr(default_factory=list)
    _judged: list = PrivateAttr(default_factory=list)

    @property
    def requests(self) -> list:
        return self._requests

    @property
    def options(self) -> list:
        return self._options

    @property
    def judged(self) -> list:
        """The verifier's inputs."""
        return self._judged

    def bind_tools(self, tools, **kw):
        return self.bind(**{k: v for k, v in kw.items() if v is not None})

    def with_structured_output(self, schema, method=None, **kw):
        def answer(messages):
            if not self.structured:
                raise ValueError("response_format is not supported")
            if schema is Grounds:
                return Grounds(work=self.work, unseen=self.unseen)
            self._judged.append(messages[-1].content)
            v = self.verdicts[min(len(self._judged), len(self.verdicts)) - 1]
            if isinstance(v, Exception):
                raise v
            v, names = v if isinstance(v, tuple) else (v, [])          # (verdict, [(what the user has called it, what it is called now)])
            return schema(names=[Name(said=said, made=made) for said, made in names], reasoning=f"근거 {len(self._judged)}", missing="빠진 요구" if v == "fail" else "", verdict=v, **({"withdrawn": "b.py"} if schema is LaterVerdict else {}))
        return RunnableLambda(answer)

    def _generate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        check_request(messages)
        self._requests.append(list(messages))
        self._options.append(kw)
        step: Any = self.steps[min(len(self._requests), len(self.steps)) - 1]
        if callable(step) and not isinstance(step, AIMessage):
            step = step(messages)
        if isinstance(step, Exception):
            raise step
        return ChatResult(generations=[ChatGeneration(message=step.model_copy(deep=True))])

    @property
    def _llm_type(self) -> str:
        return "scripted"


class Run:
    """One turn through the real agent. Several with one transcript are a session."""

    def __init__(self, root, steps, approver=lambda name, args: True, work=True, unseen=False, verdicts=("pass",), task="고쳐줘", log=None, transcript=None, structured=True, **build):
        self.model = ScriptedModel(steps=list(steps), work=work, unseen=unseen, verdicts=list(verdicts), structured=structured)
        self.phases: list[str] = []
        self.tokens: list[str] = []
        self.log = log or ToolLog()
        self.agent = Agent(self.model, self.model, Workspace(root), approver, self.tokens.append, self.phases.append, transcript, log=self.log, **build)
        self.transcript = self.agent.loop.transcript
        self.task = task

    async def go(self) -> dict:
        turn, stop = await self.agent.run(self.task)
        return {"answer": stop.answer, "verdict": turn.verdict, "verify_detail": turn.verify_detail, "retries": turn.objections.count("verify"),
                "empty_retries": turn.objections.count("empty"), "empty_reason": stop.empty_reason}

    def __call__(self) -> dict:
        self.result = asyncio.run(asyncio.wait_for(self.go(), 20))      # a deadlock fails instead of hanging the suite
        return self.result

    def notes(self, i=-1) -> list[str]:
        """Kinds of koda's own messages in the i-th request."""
        return [k for m in self.model.requests[i] if (k := note_kind(m))]

    def texts(self, i=-1) -> list[str]:
        return [m.text for m in self.model.requests[i]]
