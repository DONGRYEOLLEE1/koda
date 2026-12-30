"""A scripted model behind the real loop: every reply, failure and odd ending can be played, and every request is checked."""
from __future__ import annotations

import asyncio
from typing import Any

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables import RunnableLambda
from langchain_core.tools import ToolException
from pydantic import PrivateAttr

from koda.agent.run import Agent, Kit, Models
from koda.agent.toollog import ToolLog
from koda.agent.verify import Grounds
from koda.config import DEFAULT_CONTEXT_BUDGET, RETRY_S, ModelSettings
from koda.memory import Memory
from koda.notes import note_kind
from koda.project import Project, load_project
from koda.session import Session
from koda.transcript import Transcript
from koda.workspace import Workspace


PNG = b"\x89PNG\r\n\x1a\n"        # how a picture begins


def invoke(tool, **args) -> str:
    """What a tool says, called as the agent calls it."""
    return asyncio.run(tool.ainvoke(args))


def fails(tool, **args) -> str:
    """What a tool says when it could not do its work."""
    with pytest.raises(ToolException) as e:
        invoke(tool, **args)
    return str(e.value)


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
    work: bool = True           # what the judge of an answer without a tool call says: the request asks for work ...
    blocked: bool = False
    unseen: bool = False        # ... or the answer names facts nobody has looked at
    verdicts: list = ["pass"]
    structured: bool = True     # False: a server without structured output
    memo: str | None = "메모"    # what it writes down before the conversation is cut. That is no step. None: it is asked like for any reply
    _requests: list = PrivateAttr(default_factory=list)
    _options: list = PrivateAttr(default_factory=list)
    _judged: list = PrivateAttr(default_factory=list)
    _asked: list = PrivateAttr(default_factory=list)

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

    @property
    def asked(self) -> list:
        """What the judge of an answer without a tool call was given."""
        return self._asked

    def bind_tools(self, tools, **kw):
        return self.bind(**{k: v for k, v in kw.items() if v is not None})

    def with_structured_output(self, schema, method=None, **kw):
        def answer(messages):
            if not self.structured:
                raise ValueError("response_format is not supported")
            if schema is Grounds:
                self._asked.append(messages[-1].content)
                return Grounds(work=self.work, unseen=self.unseen, blocked=self.blocked)
            self._judged.append(messages[-1].content)
            v = self.verdicts[min(len(self._judged), len(self.verdicts)) - 1]
            if isinstance(v, Exception):
                raise v
            return schema(reasoning=f"근거 {len(self._judged)}", missing="빠진 요구" if v == "fail" else "", verdict=v)
        return RunnableLambda(answer)

    def _generate(self, messages, stop=None, run_manager=None, **kw) -> ChatResult:
        check_request(messages)
        if self.memo is not None and "the memo that you write now" in messages[-1].text:
            return ChatResult(generations=[ChatGeneration(message=says(self.memo))])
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

    def __init__(self, root, steps, approver=lambda name, args, why="": True, verdicts=("pass",), task="고쳐줘", log=None, transcript=None, structured=True, work=True,
                 unseen=False, memo="메모", window=DEFAULT_CONTEXT_BUDGET, max_calls=1000, retry_s=RETRY_S, jobs=None, seen=None, turns=list, inbox=list,
                 extra_tools=(), own_tools=(), about=None, store=None, callbacks=(), session=None, on_token=None, on_phase=None, **settings):
        """session: one that goes on, with its own transcript. settings: of ModelSettings."""
        assert settings.keys() <= ModelSettings.model_fields.keys(), settings.keys() - ModelSettings.model_fields.keys()
        self.model = ScriptedModel(steps=list(steps), verdicts=list(verdicts), structured=structured, work=work, unseen=unseen, memo=memo)
        self.phases: list[str] = []
        self.tokens: list[str] = []
        self.log = log or ToolLog(root)
        if session is None:
            session = Session(root)
            session.transcript = transcript if transcript is not None else Transcript()
        ws = Workspace(root)
        session.jobs, session.seen, session.turns = jobs or session.jobs, seen or session.seen, turns() or session.turns
        wanted = ModelSettings(_env_file=None, context_budget_tokens=window, koda_max_calls=max_calls, **settings).model_copy(update={"koda_retry_s": retry_s})
        rules = Project(rules=load_project(ws.root).rules)          # without the facts about this machine, so that a prompt is as long on every one
        kit = Kit(Memory(root), rules, store=store, shared=extra_tools, own=own_tools, about=about)
        models = Models("scripted", self.model, self.model, self.model)
        self.agent = Agent(session, ws, wanted, models, kit, approver, on_token or self.tokens.append, on_phase or self.phases.append, self.log, inbox, callbacks)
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
