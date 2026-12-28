"""The agent: one model, one set of tools and one conversation, from a request to an answer that may stand.

A round asks the model for a reply and runs the tools it calls. A reply without a call is a stop, and whether that was a good place to stop is decided in settle() and nowhere else: the checks look at the result in order, and the first that objects adds a note to the same conversation, where the agent goes on with everything it has read, changed and run.
"""
from __future__ import annotations

import asyncio
import time
from itertools import chain, repeat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from langchain_core.messages import AIMessage, SystemMessage

from ..llm import asked_to_wait, is_overflow, is_transient, learns, named_window, out_of_reach, output_limit, remember_output_limit, remember_window
from ..notes import ASIDE, MEMOS, note
from ..prompts import load_prompt
from ..transcript import ADDED, MESSAGES, Transcript, text_of
from .calls import Calls, changes_something
from .context import Context, count_tokens
from .record import compose
from .replies import GO_ON, MAYBE_CHARS, WANTED_CHARS, believes_again, broken_off, endless, receive, says_its_end, sort_out, was_cut

_WAITS_S = (2, 4, 8, 16)        # half a minute in all
_LOCAL_WAITS_S = (*_WAITS_S, 30, 60, 60, 60)    # a local server that restarts has to load its model first
_OUTAGE_S, _LOOK_AGAIN_S = 1800, 15             # a server that has answered in this request is waited for much longer: a laptop leaves its network for some minutes, and hours of work must not end with that
_BAD_IN_A_ROW = 3               # replies nobody can use, before the run ends
_JOT_TOKENS, _JOT_FROM = 4000, 3        # length of what the agent writes down before a cut; results since the last time that make it worth a call
_GO_ON_WORKING = "(koda: 적어 두었다. 도구를 부르지 말라는 것은 메모를 적는 동안뿐이었다. 이제 도구를 전과 똑같이 쓸 수 있으니, 다음 도구를 바로 호출해 하던 일을 이어서 하라.)"
_IDLE_CUTS = 3          # cuts in a row without a change, before the model is told to
_ONE_AT_A_TIME = ("(koda: 적어 두었다. 대화를 {times}번 줄이는 동안 읽기만 하고 바꾸거나 적은 파일이 없다. 한 번에 많이 읽어 창이 차고, 읽은 것이 다시 사라지기 때문이다. 앞으로는 한 번에 적게 읽어라. "
                  "고칠 것이 여러 건이면 한 건만 골라 그 파일의 필요한 곳만 읽고, 고치고, 확인하고, 끝났다고 표시한 뒤 다음 건으로 넘어간다. "
                  "로그나 자료를 조사하는 일이면 통째로 읽지 말고 명령으로 걸러 내고, 알아낸 값은 그때그때 `/tmp` 의 파일에 적어 둔다. 맡은 일은 끝까지 하라. 도구는 전과 똑같이 쓸 수 있다.)")
_MERGE_FROM, _MERGED = 0.5, 0.35        # shares of a record: what the memos of a request may take together, and the one that replaces them
_ALL_OF_IT = "(koda: 작업하는 도중에 사용자가 한 말이다. 그만두거나 바꾸라는 말이면 그대로 따르고, 덧붙인 말이면 하던 일도 마저 끝내라. 답에는 앞의 요청에서 한 일까지 함께 적어라.)"
_MOST_TEXT = 12_000             # characters of text before a call, right after a thought that ran into its limit. In recorded runs none had more than 4,500 that was of use
_MISLED = 3         # replies in a row that koda asks for anew because they begin with a false belief, see believes_again()
_IGNORED = 2                    # replies that still call tools after the last call for an answer
_REFUSED = 6                    # prompts that did not fit, each a fifth smaller than the one before. A server can count far more than koda does
REPORT = "report"               # kind of the note that asks for the answer alone, without further tool calls


@dataclass
class Stop:
    """Where the agent stopped. answer is what the user gets; empty_reason says why there is none. taken_back: koda has sent the agent on from this answer and told the screen that it does not count. now: the part of the answer that was given at this stop, without what was answered before the user added something."""

    answer: str = ""
    finish: str = "unknown"
    taken_back: bool = False
    now: str = ""

    @property
    def empty(self) -> bool:
        return not self.answer.strip()

    @property
    def empty_reason(self) -> str:
        if not self.empty:
            return ""
        if self.finish == "length":
            return "length_truncation"
        return "unknown" if self.finish == "unknown" else "no_content"


@dataclass(frozen=True)
class Check:
    name: str
    run: Callable[[Stop], Awaitable[str]]       # the note for the model, or "" when the answer may stand
    phase: str = ""                             # shown to the user when the agent is sent back
    times: int = 1                              # how often it may object


@dataclass
class Turn:
    """One request of the user, with everything that belongs to it alone."""

    task: str
    start: int = 0                                          # entry of the request in the transcript
    objections: list[str] = field(default_factory=list)     # checks that sent the agent back
    said: str = ""                                          # answer to the request as it was before the user added something
    said_at: float = 0.0                                    # when it was given
    unmerged: bool = False                                  # one memo in place of all the others got too long
    verdict: str | None = None
    verify_detail: str = ""
    old_tests: str = ""                                     # the tests from before that it has changed, for the user


class Loop:
    def __init__(self, model, system: str, transcript: Transcript, context: Context, calls: Calls, on_token, on_phase, callbacks=(), inbox: Callable[[], list[str]] = list, facts: Callable[[], str] = str,
                 new_head: Callable[[], str] | None = None, brief=None, short=None, thinks: int = 0):
        """brief: the same model with little room to think. short: with less than usual, and thinks: tokens of thinking it usually has, 0 for no limit. inbox: what the user has sent since the last look, while the agent is at work. facts: what a record has to say about the state of things besides the conversation. new_head: writes the system prompt anew once the conversation is cut."""
        self.model, self.system = model, SystemMessage(system)
        self.transcript, self.context, self.calls = transcript, context, calls
        self.on_token, self.on_phase = on_token, on_phase
        self.config = {"callbacks": list(callbacks)}
        self._aside = {**self.config, "tags": [ASIDE]}
        self.inbox, self.facts, self._new_head = inbox, facts, new_head
        self.local = False          # the model runs on the user's own server, which is worth waiting for
        self.turn = Turn("")
        self._bad = 0               # replies in a row nobody could use
        self.answered = False           # whether the server has, in this turn
        self._ends_well = any(e.kind == "ai" and says_its_end(e.data.get("meta")) for e in transcript.entries[-50:])
        tools = list(calls.tools.values())
        self._with_tools = model.bind_tools(tools) if tools else model
        self._no_calls = model.bind_tools(tools, tool_choice="none") if tools else model       # the tools stay in the prompt, or the server would read everything again
        self._brief = (brief or model).bind_tools(tools, tool_choice="none") if tools else brief or model
        self._short, self._thinks = (short.bind_tools(tools) if tools else short) if short else None, thinks
        self._circled = self._half = False

    # --- a request ---

    async def run(self, turn: Turn, checks: list[Check]) -> Stop:
        now = len(self.transcript.entries)
        if self.transcript.begun(now) == now:       # what was broken off is not finished: its thoughts go like those of a running request, after a memo
            self.context.tidy()
        turn.start = self.context.request = self.transcript.user(turn.task).n
        self.turn = turn
        try:
            return await self.settle(checks)
        except BaseException:       # stopped by the user, or the server is gone: the conversation has to stay one that can go on
            self.transcript.close_calls()
            raise

    async def settle(self, checks: list[Check]) -> Stop:
        best: Stop | None = None        # the last answer with text: a continuation that breaks or says nothing must not lose it
        turn = self.turn
        while True:
            try:
                stop = await self.work()
            except Exception as e:
                if best is None:
                    raise
                self.on_phase(f"이어서 진행하지 못함({type(e).__name__}). 앞의 답을 쓴다")
                if turn.verdict != "fail":      # the answer was sent back for a reason, so it is not shown as if all were well
                    turn.verdict, turn.verify_detail = "unverified", f"답을 고치던 중 모델 호출이 실패해({type(e).__name__}) 그 전의 답을 보인다. 뒤에 나온 결과는 이 답에 들어 있지 않다."
                return best
            best = best or (Stop(turn.said) if turn.said else None)
            silent = stop.empty and best is not None and "empty" in turn.objections
            if silent:      # not before it was asked: the older answer can be the one that was refused
                stop.answer, stop.taken_back = best.answer, best.taken_back
            elif stop.empty and "empty" in turn.objections and REPORT not in turn.objections:
                # The work may be done and only the report missing. The same agent writes it, without further tool calls.
                self._send_back(REPORT, load_prompt("empty_recover"))
                continue
            if not stop.empty:
                best = stop
            for check in checks if stop.finish != "content_filter" else ():       # the service would only end the next one as well
                text = await check.run(stop)
                if text and turn.objections.count(check.name) < check.times and (check.name == "empty" or not self.calls.limits.spent):
                    if check.name == "no_work":     # a claim without any work is nothing to fall back on
                        best = None
                    if check.name != "empty":       # new instructions, so what the agent was stuck in before does not count against it
                        self.calls.limits.forgive()
                    phase = check.phase or f"retry:{stop.empty_reason or check.name}"
                    stop.taken_back = stop.taken_back or phase.startswith("retry:")
                    self.on_phase(phase)
                    self._send_back(check.name, text)
                    break
            else:
                if silent and turn.verdict is None:
                    turn.verdict, turn.verify_detail = "unverified", "뒤에 나온 결과를 보고 모델이 답하지 않아 그 전의 답을 보인다."
                return stop

    def _send_back(self, kind: str, text: str) -> None:
        self.turn.objections.append(kind)
        if kind in ("no_work", "verify"):       # refuted, and the note asks for the whole answer again. What the result of a command refutes is known where it is waited for
            self.turn.said = ""
        self.transcript.note(kind, text, stands=bool(self.turn.said))

    @property
    def tool_calls(self) -> int:
        """Tool calls the model asked for since the request, run or not. A call the user declined is not the same as no attempt."""
        return sum(len(e.data["calls"]) for e in self.transcript.entries[self.turn.start:] if e.kind == "ai")

    # --- until the next stop ---

    async def work(self) -> Stop:
        ignored = 0
        report = bool(self.turn.objections) and self.turn.objections[-1] == REPORT
        limits = self.calls.limits
        told = False
        while True:
            half = self.transcript.answer_in(self.turn.start).strip() if self._half else ""
            if self.heard():
                self._half = False
                if half:        # the first part of an answer stands on the screen. Whether the model goes on with it or begins anew, it is not lost
                    self.turn.said, self.turn.said_at = "\n\n".join(filter(None, [self.turn.said, half])), time.time()
                if not self.turn.said:      # its one answer is for all of it. Left alone, the model speaks of the last wish and not of what it has made
                    self.transcript.note("added", _ALL_OF_IT)
            if limits.over and not told:
                told = True
                self.transcript.note("limit", f"(koda: {limits.over}. 도구를 호출하지 말고 지금까지의 결과로 답하라. 끝낸 것과 끝내지 못한 것을 구분해 적어라.)")
            reply = await self.reply(answer_only=report or bool(limits.over))
            got = sort_out(reply, self.calls.tools, self._circled, self._last_round)
            if endless(reply) or got.bad and got.keep is None and text_of(reply.content).strip():       # what was dropped goes from the screen too
                self.on_phase("retry:endless")
            self._circled = got.circles
            self._half = got.note == GO_ON or self._half and got.bad and got.keep is None       # the first part of an answer stands and waits for its end
            if got.keep is not None:
                self.transcript.ai(got.keep)
            for answer in got.answers:
                self.transcript.tool(answer)
            self._bad = self._bad + 1 if got.bad else 0
            stuck = self._bad > _BAD_IN_A_ROW
            if got.note and not stuck:
                self.transcript.note("cut", GO_ON if self._half else got.note)
            if got.calls:
                if report or limits.over:
                    ignored += 1
                await self.calls.run(got.calls, self.transcript.tool)
            if stuck or ignored > _IGNORED:
                return self._stop(reply)
            if not got.calls and not got.bad:
                stop = self._stop(reply)
                if not self.heard():
                    return stop
                if not stop.empty:      # an answer to what was asked so far. What comes now answers the words that came in between
                    self.turn.said, self.turn.said_at = stop.answer, time.time()

    @property
    def _last_round(self) -> bool:
        """Whether a text that goes in circles may stand now. The tries before went round as well, so it is what the user wants, or all there will be."""
        return self._circled and self._bad >= _BAD_IN_A_ROW

    def heard(self) -> bool:
        """Takes what the user has said meanwhile into the conversation. False when there is nothing."""
        texts = self.inbox()
        for text in texts:
            self.turn.task += ADDED + text
            self.transcript.user(text)
        return bool(texts)

    def _stop(self, reply) -> Stop:
        meta, answer = reply.response_metadata or {}, self.transcript.answer_in(self.turn.start).strip("\n")
        return Stop("\n\n".join(filter(None, [self.turn.said, answer])) if answer.strip() else "", meta.get("finish_reason") or "unknown", now=answer)

    # --- one reply ---

    async def reply(self, answer_only: bool = False):
        """The next reply of the model. A prompt that does not fit is made smaller."""
        if self.context.full:
            await self.jot()
            self.make_room()
        refused, misled, alone = 0, 0, self._nobody_spoke()
        circles = WANTED_CHARS if self._last_round else MAYBE_CHARS if self._circled else 0
        while True:
            try:
                after_a_cut = self._thought_long() and not answer_only
                most = _MOST_TEXT if after_a_cut and not self._bad else 0       # once: a second long text is what the model means to say, such as a whole script the user wants to see
                reply = await self._ask(self.transcript.view(), answer_only, self.context.reply_limit(overflowed=refused > 0), self._short if after_a_cut else None, most=most, circles=circles, stands=self._last_round, alone=alone and misled < _MISLED)
                if not alone or not believes_again(reply):
                    return reply
                misled += 1
                if misled <= _MISLED and (text_of(reply.content) or reply.tool_calls):      # it came in one piece, and what it says is on the screen
                    self.on_phase("retry:endless")
                if misled > _MISLED:        # it can not be talked out of it, but the next step need not read it
                    return reply.model_copy(update={"additional_kwargs": {k: v for k, v in reply.additional_kwargs.items() if k != "reasoning_content"}})
            except Exception as e:
                if is_overflow(e) and refused < _REFUSED:
                    refused += 1
                    if 0 < (named := named_window(e)) < self.context.window:
                        self.context.smaller(named)
                        remember_window(self.model, named)
                        if self.context.full:
                            self.make_room()
                    # Many servers add the reply they were asked for to the prompt, so a shorter reply may be all it takes.
                    elif refused > 1 or self.context.reply_limit(overflowed=True) == self.context.reply_limit():
                        self.context.smaller()
                        self.make_room()
                elif learns(self.model, e):         # before the next: a server that does not know max_completion_tokens names no limit
                    continue
                elif 0 < (limit := output_limit(e, self.context.max_output)) < self.context.max_output:
                    remember_output_limit(self.model, limit)
                    self.context.cap_reply(limit)
                else:
                    raise

    def _nobody_spoke(self) -> bool:
        """Whether the user has said nothing since the last reply, and never the same thing twice."""
        said = [" ".join(e.data["text"].split()) for e in self.transcript.entries if e.kind == "user"]
        last = next((e for e in reversed(self.transcript.entries) if e.kind in MESSAGES), None)
        at_work = last is not None and (last.kind == "tool" or last.kind == "note" and last.data["note"] == "jotted")
        return at_work and bool(said) and said.count(said[-1]) == 1

    def _thought_long(self) -> bool:
        """Whether the last thought ran into its limit. Its end is missing then, and the model thinks the same again from the beginning, up to eight times in a row in recorded runs. With less room it goes on from what is there."""
        last = next((e for e in reversed(self.transcript.entries[self.turn.start:]) if e.kind == "ai"), None)
        used = ((last.data.get("usage") or {}).get("output_token_details") or {}).get("reasoning") if last else 0
        return bool(self._thinks) and (used or 0) >= self._thinks * 0.99

    async def _ask(self, messages: list, answer_only: bool, tokens: int | None, model=None, on_token=None, config=None, **bounds):
        """One reply to these messages. A dropped or overloaded connection repeats only this call. bounds: see receive()."""
        model, no_end = model or (self._no_calls if answer_only else self._with_tools), False
        options = {"max_completion_tokens": tokens} if tokens else {}

        def shown(text: str) -> None:
            self.transcript.writing += text
            self.on_token(text)

        waits, away = _LOCAL_WAITS_S if self.local else _WAITS_S, 0.0
        for wait in chain(waits, repeat(None)):
            if on_token is None:
                self.transcript.writing = ""
            try:
                reply = await receive(model.astream([self.system, *messages], config or self.config, **options), on_token or shown, self.on_phase, **bounds)
                if broken_off(reply, self._ends_well and not no_end):
                    no_end = True           # twice in a row it is the way of this server, which may be another one than before
                    raise ConnectionError("the server broke off in the middle of a reply")
                if (said := says_its_end(reply.response_metadata)) is not None:
                    self._ends_well = said
                self.answered = True
                return reply
            except Exception as e:
                if not is_transient(e):
                    raise
                if wait is None:
                    if not (self.answered and out_of_reach(e) and away < _OUTAGE_S):
                        raise
                    if not away:
                        self.on_phase("context:모델 서버를 기다리는 중")
                    away += _LOOK_AGAIN_S
                    await asyncio.sleep(_LOOK_AGAIN_S)
                    continue
                # The text streamed so far belongs to the failed attempt. A call beside the conversation has streamed none, and what stands on the screen then counts.
                self.on_phase(f"retry:{type(e).__name__}" if config is None else "context:모델 서버를 기다리는 중")
                await asyncio.sleep(max(wait, asked_to_wait(e)))

    # --- room in the window ---

    async def jot(self, at_work: bool = True) -> None:
        """Before old results go out of sight the agent writes down what it still needs of them. A record keeps what was said, and what a file told the agent it has often only thought: without this step it read the same notes three times in tests. The whole conversation is in the server's cache at this moment, so it costs the writing and nothing else."""
        entries = self.transcript.entries
        last = next((e.n for e in reversed(entries) if e.kind == "note" and e.data["note"] in MEMOS), -1)
        kind = "merge" if not self.turn.unmerged and self._memos() > self.context.record_room * _MERGE_FROM else "jot"
        room = max(_JOT_TOKENS, int(self.context.record_room * _MERGED)) if kind == "merge" else _JOT_TOKENS
        room = min(room, self.context.reply_limit() or room)
        if sum(e.kind == "tool" for e in entries[last + 1:]) < _JOT_FROM or room < 1024:
            return
        self.on_phase("context:앞부분을 줄이기 전에 알아낸 것을 적는 중")
        while True:
            question = load_prompt(kind).format(chars=room * 3 // 2)
            try:
                reply = await self._ask(self.transcript.view(note(kind, question)), True, room, self._brief, lambda text: None, self._aside, stands=kind == "jot")        # one that ends in circles has said something before
            except Exception as e:      # a help, not a condition: the cut has to come either way
                if learns(self.model, e):
                    continue
                return
            if kind == "jot" or not (was_cut(reply) or endless(reply)):
                break
            self.turn.unmerged = True       # the next one would be longer still
            kind, room = "jot", min(room, _JOT_TOKENS)      # half of it must not replace the others, and what is new has to be written down all the same
        if text := text_of(reply.content).strip():
            self.transcript.note(kind, question)
            self.transcript.ai(AIMessage(text, usage_metadata=reply.usage_metadata))
            if at_work:
                idle = self._cuts_without_work() + 1
                self.transcript.note("jotted", _ONE_AT_A_TIME.format(times=idle) if idle >= _IDLE_CUTS else _GO_ON_WORKING)

    def _cuts_without_work(self) -> int:
        """Cuts in a row between which nothing was changed. A model that opens ten files at once fills its window with them, loses them again and never gets to the work: 14 times in eleven minutes in a test."""
        cuts = 0
        for e in reversed(self.transcript.entries[self.turn.start:]):
            if e.kind == "ai" and any(changes_something(c) for c in e.data["calls"]):
                break
            cuts += e.kind == "note" and e.data["note"] == "jotted"
        return cuts

    def _memos(self) -> int:
        """Tokens of what the agent has written down in the running request since it last put it all together."""
        out = []
        for before, e in zip(self.transcript.entries[self.turn.start:], self.transcript.entries[self.turn.start + 1:]):
            if e.kind == "ai" and before.kind == "note" and before.data["note"] in MEMOS:
                out = [*(out if before.data["note"] == "jot" else []), AIMessage(text_of(e.data["content"]))]
        return count_tokens(out)

    def make_room(self) -> None:
        """Nothing a model has to be asked for, so it costs one reading of what is left and nothing else."""
        if self.context.shorten():
            self.on_phase("context:오래된 도구 결과를 줄임")
            return
        first = self.context.recent()
        if self.context.old(first):
            self.on_phase("context:앞부분을 기록으로 줄임")
            self.start_over(first, self.turn.start)
        if self.context.squeeze():
            self.on_phase("context:한 번에 받은 결과가 많아 줄임")

    def start_over(self, first: int, current: int) -> None:
        """A record in place of everything before entry `first`. The server has to read much of the conversation again now, so this is the time for a new system prompt too. current: entry of the running request."""
        asked = "\n".join(e.data["text"] for e in self.transcript.entries[self.transcript.begun(current):first] if e.kind == "user")
        text = compose(self.transcript, first, current, self.facts(), lambda text: self.context.fits_record(text, asked))
        self.context.replace(text, first)
        if self._new_head:
            self.system = SystemMessage(self._new_head())
